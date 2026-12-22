"""Direct unit tests for named value resolution and secret masking.

Mutation testing put a number on why these are needed. mutmut's forked worker
crashed on 54 of this module's mutants, so it scored nothing at all for as long
as the crash went unexplained. Reconciled out of process, every one of those 54
turned out to be a survivor: the module sat at 52% while reading as covered,
because everything that reached it did so through the gateway, on the way to
asserting something else.

Masking is the part that matters most. A mutant surviving in `mask_secret_data`
means nothing in the suite would notice a secret being written out in the clear.
"""

from __future__ import annotations

import json
import ssl
from typing import Any

import httpx
import pytest

from app import certificate_security, named_values, workload_identity
from app.config import GatewayConfig, KeyVaultNamedValueConfig, NamedValueConfig
from app.named_values import (
    mask_secret_data,
    mask_secret_text,
    named_value_env_var,
    resolve_named_value,
    resolve_named_values_in_text,
    secret_named_value_map,
    validate_named_value_references,
)


def _config(**named_values: NamedValueConfig) -> GatewayConfig:
    return GatewayConfig(allow_anonymous=True, named_values=dict(named_values))


# --- the environment variable name -----------------------------------------


def test_the_env_var_name_is_the_prefixed_upper_cased_name() -> None:
    assert named_value_env_var("tenant") == "APIM_NAMED_VALUE_TENANT"


def test_runs_of_punctuation_collapse_to_one_underscore() -> None:
    assert named_value_env_var("api--key.v2") == "APIM_NAMED_VALUE_API_KEY_V2"


def test_leading_and_trailing_punctuation_is_dropped_not_kept_as_underscores() -> None:
    assert named_value_env_var("  -api-key-  ") == "APIM_NAMED_VALUE_API_KEY"


def test_a_name_with_nothing_usable_in_it_falls_back_to_the_bare_prefix() -> None:
    assert named_value_env_var("---") == "APIM_NAMED_VALUE"
    assert named_value_env_var("") == "APIM_NAMED_VALUE"


def test_digits_survive_the_normalisation() -> None:
    assert named_value_env_var("key1") == "APIM_NAMED_VALUE_KEY1"


def test_only_underscores_are_trimmed_from_the_normalised_name() -> None:
    """A letter at either end stays, however much it looks like padding.

    The trim runs before the upper-casing, so the letter that pins this has to be
    upper case in the name itself.
    """
    assert named_value_env_var("-X-api-X-") == "APIM_NAMED_VALUE_X_API_X"


# --- resolution order ------------------------------------------------------


def test_a_name_the_config_does_not_declare_resolves_to_nothing() -> None:
    assert resolve_named_value(_config(), "absent") is None


def test_a_configured_value_resolves_from_the_config() -> None:
    resolved = resolve_named_value(_config(tenant=NamedValueConfig(value="acme")), "tenant")

    assert resolved is not None
    assert resolved.name == "tenant"
    assert resolved.value == "acme"
    assert resolved.is_secret is False
    assert resolved.source == "config"
    assert resolved.env_var_name == "APIM_NAMED_VALUE_TENANT"


def test_a_configured_value_marked_secret_stays_secret() -> None:
    resolved = resolve_named_value(_config(token=NamedValueConfig(value="s3cret", secret=True)), "token")

    assert resolved is not None
    assert resolved.is_secret is True
    assert resolved.source == "config"


def test_the_environment_overrides_the_configured_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APIM_NAMED_VALUE_TENANT", "from-env")
    resolved = resolve_named_value(_config(tenant=NamedValueConfig(value="acme")), "tenant")

    assert resolved is not None
    assert resolved.name == "tenant"
    assert resolved.value == "from-env"
    assert resolved.source == "env"
    assert resolved.is_secret is False
    assert resolved.env_var_name == "APIM_NAMED_VALUE_TENANT"


def test_an_empty_environment_override_still_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only an unset variable defers to the config: an empty one is a value."""
    monkeypatch.setenv("APIM_NAMED_VALUE_TENANT", "")
    resolved = resolve_named_value(_config(tenant=NamedValueConfig(value="acme")), "tenant")

    assert resolved is not None
    assert resolved.value == ""
    assert resolved.source == "env"


def test_an_environment_override_of_a_secret_is_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APIM_NAMED_VALUE_TOKEN", "from-env")
    resolved = resolve_named_value(_config(token=NamedValueConfig(value="s3cret", secret=True)), "token")

    assert resolved is not None
    assert resolved.is_secret is True


def test_an_environment_override_of_a_key_vault_value_is_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APIM_NAMED_VALUE_TOKEN", "from-env")
    resolved = resolve_named_value(
        _config(token=NamedValueConfig(value_from_key_vault=KeyVaultNamedValueConfig(secret_id="https://kv/secret"))),
        "token",
    )

    assert resolved is not None
    assert resolved.value == "from-env"
    assert resolved.is_secret is True
    assert resolved.source == "env"


def test_a_key_vault_value_with_nothing_to_resolve_it_from_is_a_secret_with_no_value() -> None:
    resolved = resolve_named_value(
        _config(token=NamedValueConfig(value_from_key_vault=KeyVaultNamedValueConfig(secret_id="https://kv/secret"))),
        "token",
    )

    assert resolved is not None
    assert resolved.name == "token"
    assert resolved.value is None
    assert resolved.is_secret is True
    assert resolved.source == "key_vault"
    assert resolved.env_var_name == "APIM_NAMED_VALUE_TOKEN"


# --- substitution in text --------------------------------------------------


def test_a_named_value_is_substituted_into_text() -> None:
    cfg = _config(tenant=NamedValueConfig(value="acme"))

    assert resolve_named_values_in_text("https://{{tenant}}.example", cfg) == "https://acme.example"


def test_surrounding_whitespace_inside_the_braces_is_ignored() -> None:
    cfg = _config(tenant=NamedValueConfig(value="acme"))

    assert resolve_named_values_in_text("{{  tenant  }}", cfg) == "acme"


def test_every_occurrence_is_substituted() -> None:
    cfg = _config(a=NamedValueConfig(value="1"), b=NamedValueConfig(value="2"))

    assert resolve_named_values_in_text("{{a}}-{{b}}-{{a}}", cfg) == "1-2-1"


def test_an_unknown_or_unresolved_name_is_left_exactly_as_written() -> None:
    cfg = _config(
        token=NamedValueConfig(value_from_key_vault=KeyVaultNamedValueConfig(secret_id="https://kv/secret")),
    )

    assert resolve_named_values_in_text("{{absent}}", cfg) == "{{absent}}"
    assert resolve_named_values_in_text("{{token}}", cfg) == "{{token}}"


def test_named_values_are_single_pass_and_do_not_nest() -> None:
    """Named values containing another reference are not recursively expanded.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-howto-properties
    """
    cfg = _config(
        outer=NamedValueConfig(value="{{inner}}"),
        inner=NamedValueConfig(value="resolved"),
    )

    assert resolve_named_values_in_text("{{outer}}", cfg) == "{{inner}}"


def test_policy_named_value_validation_rejects_unknown_references() -> None:
    """A policy may reference only named values declared in the service.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-howto-properties
    """
    with pytest.raises(ValueError, match="unknown named value"):
        validate_named_value_references("<set-body>{{missing}}</set-body>", _config())


def test_every_unknown_named_value_is_listed_once_in_order() -> None:
    with pytest.raises(ValueError, match=r"^unknown named value referenced by policy: first, second$"):
        validate_named_value_references("<set-body>{{second}}{{first}}{{second}}</set-body>", _config())


# --- which values count as secrets -----------------------------------------


def test_the_secret_map_holds_only_secrets_that_have_a_value() -> None:
    cfg = _config(
        plain=NamedValueConfig(value="visible"),
        token=NamedValueConfig(value="s3cret", secret=True),
        empty=NamedValueConfig(value="", secret=True),
        vaulted=NamedValueConfig(value_from_key_vault=KeyVaultNamedValueConfig(secret_id="https://kv/secret")),
    )

    assert secret_named_value_map(cfg) == {"token": "s3cret"}


def test_the_secret_map_follows_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APIM_NAMED_VALUE_TOKEN", "from-env")
    cfg = _config(token=NamedValueConfig(value="s3cret", secret=True))

    assert secret_named_value_map(cfg) == {"token": "from-env"}


# --- masking ---------------------------------------------------------------


def _secret_config() -> GatewayConfig:
    return _config(
        token=NamedValueConfig(value="s3cret", secret=True),
        other=NamedValueConfig(value="hunter2", secret=True),
        plain=NamedValueConfig(value="visible"),
    )


def test_every_secret_is_masked_wherever_it_appears_in_the_text() -> None:
    masked = mask_secret_text("s3cret and hunter2 and s3cret and visible", _secret_config())

    assert masked == "*** and *** and *** and visible"


def test_text_with_no_secret_in_it_is_unchanged() -> None:
    assert mask_secret_text("nothing here", _secret_config()) == "nothing here"


def test_masking_a_string_masks_its_secrets() -> None:
    assert mask_secret_data("token=s3cret", _secret_config()) == "token=***"


def test_masking_bytes_returns_masked_text() -> None:
    assert mask_secret_data(b"token=s3cret", _secret_config()) == "token=***"


def test_undecodable_bytes_are_replaced_rather_than_raising() -> None:
    assert mask_secret_data(b"\xffs3cret", _secret_config()) == "�***"


def test_masking_a_dict_masks_the_values_and_stringifies_the_keys() -> None:
    assert mask_secret_data({"a": "s3cret", 1: "hunter2"}, _secret_config()) == {"a": "***", "1": "***"}


def test_masking_a_list_masks_every_item() -> None:
    assert mask_secret_data(["s3cret", "clean"], _secret_config()) == ["***", "clean"]


def test_masking_reaches_secrets_nested_inside_lists_and_dicts() -> None:
    payload = {"outer": [{"inner": "s3cret"}, ["hunter2"]]}

    assert mask_secret_data(payload, _secret_config()) == {"outer": [{"inner": "***"}, ["***"]]}


def test_a_value_that_is_not_text_or_a_container_passes_through_unchanged() -> None:
    cfg = _secret_config()

    assert mask_secret_data(7, cfg) == 7
    assert mask_secret_data(None, cfg) is None
    assert mask_secret_data(True, cfg) is True


def test_a_secret_that_holds_another_is_masked_whole() -> None:
    """Whichever comes first in the table: the short one must not be replaced inside the long one."""
    short = NamedValueConfig(value="hunter2", secret=True)
    long = NamedValueConfig(value="hunter2-and-the-rest-of-the-password", secret=True)
    for config in (_config(short=short, long=long), _config(long=long, short=short)):
        assert mask_secret_text("token=hunter2-and-the-rest-of-the-password", config) == "token=***"
        assert mask_secret_data({"echo": "HUNTER2-and-the-rest-of-the-password hunter2"}, config) == {"echo": "*** ***"}


def test_renaming_a_named_value_keeps_a_gateway_access_token() -> None:
    from app.named_values import rename_named_value_references

    config = GatewayConfig.model_validate(
        {
            "named_values": {"nv": {"value": "v"}},
            "gateways": {"edge": {"access_token": "real-gateway-token"}},
            "policy_fragments": {"frag": '<fragment><set-variable name="a" value="{{ nv }}" /></fragment>'},
        }
    )
    renamed = rename_named_value_references(config, "nv", "Renamed")
    token = renamed.gateways["edge"].access_token
    assert token is not None and token.get_secret_value() == "real-gateway-token"
    assert "{{Renamed}}" in renamed.policy_fragments["frag"]


# --- the local vault client ------------------------------------------------


def test_the_vault_client_checks_the_configured_revocation_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APIM_LOCAL_VAULT_CRL_FILE", "/certs/vault.crl")
    seen: list[Any] = []

    def recording(backend: Any) -> ssl.SSLContext:
        seen.append(backend)
        return ssl.create_default_context()

    monkeypatch.setattr(certificate_security, "tls_context", recording)

    named_values._vault_http_client(_config(), "https://vault.test").close()

    assert [backend.crl_file for backend in seen] == ["/certs/vault.crl"]


def test_the_vault_client_is_short_lived_and_goes_only_where_it_is_told() -> None:
    """No proxy from the environment and no redirect: the request carries a credential."""
    with named_values._vault_http_client(_config(), "https://vault.test") as client:
        assert client.timeout == httpx.Timeout(2)
        assert client.trust_env is False
        assert client.follow_redirects is False


# --- reading from the local vault ------------------------------------------

_SECRET_ID = "https://kv.example/secrets/token"


class _Vault:
    """A local vault that answers every request with `body`."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, base: str = "http://vault.test") -> None:
        self.requests: list[httpx.Request] = []
        self.body = json.dumps({"value": "from-vault"}).encode()
        monkeypatch.setenv("APIM_LOCAL_VAULT_BASE_URL", base)
        monkeypatch.setattr(named_values, "_vault_http_client", self._client)

    def _client(self, config: GatewayConfig, base: str) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self._answer))

    def _answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(200, content=self.body)

    def holds(self, value: object, *, size: int | None = None) -> None:
        """Answer with `value`, padded to a response of exactly `size` bytes when one is given."""
        self.body = json.dumps({"value": value}).encode()
        if size is not None:
            self.body += b" " * (size - len(self.body))


def _demo_config() -> GatewayConfig:
    return GatewayConfig(allow_anonymous=True, workload_identity={"mode": "demo"})


def _read(**options: Any) -> str | None:
    return named_values._local_vault_value(_SECRET_ID, _demo_config(), **options)


def test_demo_mode_sends_the_local_key_as_the_bearer_token(monkeypatch: pytest.MonkeyPatch) -> None:
    vault = _Vault(monkeypatch)
    monkeypatch.setenv("APIM_LOCAL_VAULT_KEY", "demo-key")

    assert _read() == "from-vault"
    assert vault.requests[0].headers["Authorization"] == "Bearer demo-key"


def test_demo_mode_without_a_local_key_sends_an_empty_bearer_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APIM_LOCAL_VAULT_KEY", raising=False)

    assert named_values._vault_authorization(_demo_config(), None) == "Bearer "


def test_signed_mode_without_an_audience_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APIM_LOCAL_VAULT_RESOURCE", raising=False)

    with pytest.raises(ValueError) as refused:
        named_values._vault_authorization(_config(), None)

    assert str(refused.value) == "Signed local vault authentication requires an audience resource"


def test_a_key_vault_value_is_read_as_the_identity_it_names(monkeypatch: pytest.MonkeyPatch) -> None:
    vault = _Vault(monkeypatch)
    monkeypatch.setenv("APIM_LOCAL_VAULT_RESOURCE", "api://vault")
    monkeypatch.setattr(
        workload_identity, "issue_workload_token", lambda _config, resource, client_id: f"{resource}|{client_id}"
    )
    reference = KeyVaultNamedValueConfig(secret_id=_SECRET_ID, identity_client_id="client-1")

    resolved = resolve_named_value(_config(token=NamedValueConfig(value_from_key_vault=reference)), "token")

    assert resolved is not None and resolved.value == "from-vault"
    assert vault.requests[0].headers["Authorization"] == "Bearer api://vault|client-1"


@pytest.mark.parametrize(
    ("base", "asked"),
    [
        ("http://vault.test/", "http://vault.test/secrets/token"),
        ("http://vault.test/proxyX", "http://vault.test/proxyX/secrets/token"),
    ],
)
def test_only_trailing_slashes_are_trimmed_from_the_vault_base(
    monkeypatch: pytest.MonkeyPatch, base: str, asked: str
) -> None:
    vault = _Vault(monkeypatch, base=base)

    _read()

    assert str(vault.requests[0].url) == asked


@pytest.mark.parametrize(
    ("base", "secret_id"),
    [
        ("http://", _SECRET_ID),
        ("ftp://vault.test", _SECRET_ID),
        ("http://vault.test", "ftp://kv.example/secrets/token"),
    ],
)
def test_a_vault_mapping_needs_web_urls_and_a_vault_host(base: str, secret_id: str) -> None:
    with pytest.raises(ValueError) as refused:
        named_values._vault_secret_path(base.rstrip("/"), secret_id)

    assert str(refused.value) == "Invalid local vault URL mapping"


@pytest.mark.parametrize("path", ["/secrets/Token", "/secrets/API-Key_2/Version1"])
def test_a_secret_identifier_may_be_http_and_use_either_letter_case(path: str) -> None:
    assert named_values._vault_secret_path("http://vault.test", "http://kv.example" + path) == path


def test_an_identifier_that_is_not_a_secret_path_is_refused() -> None:
    with pytest.raises(ValueError) as refused:
        named_values._vault_secret_path("http://vault.test", "https://kv.example/keys/token")

    assert str(refused.value) == "Invalid named value secret identifier path"


@pytest.mark.parametrize("length", [1, 4096])
def test_a_vault_secret_may_be_as_short_as_one_character_or_as_long_as_the_limit(
    monkeypatch: pytest.MonkeyPatch, length: int
) -> None:
    _Vault(monkeypatch).holds("v" * length)

    assert _read() == "v" * length


@pytest.mark.parametrize("value", ["", "v" * 4097, ["not text"]])
def test_a_vault_secret_outside_those_bounds_or_not_text_is_refused(
    monkeypatch: pytest.MonkeyPatch, value: object
) -> None:
    _Vault(monkeypatch).holds(value)

    with pytest.raises(ValueError) as refused:
        _read()

    assert str(refused.value) == "Local vault secret must contain 1 to 4096 characters"


@pytest.mark.parametrize(("limit", "size"), [(4096, 32768), (40000, 41024)])
def test_a_vault_response_at_the_size_bound_is_read(monkeypatch: pytest.MonkeyPatch, limit: int, size: int) -> None:
    _Vault(monkeypatch).holds("from-vault", size=size)

    assert _read(value_limit=limit) == "from-vault"


@pytest.mark.parametrize(("limit", "size"), [(4096, 32769), (40000, 41025)])
def test_a_vault_response_past_the_size_bound_is_refused(
    monkeypatch: pytest.MonkeyPatch, limit: int, size: int
) -> None:
    """The bound is 32 KB, or the value limit and 1 KB of JSON round it when that is more."""
    _Vault(monkeypatch).holds("from-vault", size=size)

    with pytest.raises(ValueError) as refused:
        _read(value_limit=limit)

    assert str(refused.value) == "Local vault response exceeds 32 KB"


def test_a_vault_answer_that_is_not_the_expected_json_is_reported_without_its_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _Vault(monkeypatch).body = b"<html>s3cret</html>"

    with pytest.raises(ValueError) as refused:
        _read()

    assert str(refused.value) == "Unable to resolve local vault secret"


# --- renaming --------------------------------------------------------------


def test_renaming_leaves_the_named_values_own_text_alone() -> None:
    """Named values do not nest, so a reference written inside one is only text."""
    config = _config(nv=NamedValueConfig(value="v"), other=NamedValueConfig(value="{{nv}}"))

    renamed = named_values.rename_named_value_references(config, "nv", "Renamed")

    assert renamed.named_values["other"].value == "{{nv}}"


def test_renaming_reaches_a_reference_in_any_sequence_the_config_holds() -> None:
    config = GatewayConfig.model_validate(
        {
            "apis": {
                "a": {
                    "name": "a",
                    "path": "a",
                    "upstream_base_url": "http://upstream.test",
                    "schemas": {"s": {"content_type": "application/json", "definitions": {"d": ("{{nv}}",)}}},
                }
            }
        }
    )

    renamed = named_values.rename_named_value_references(config, "nv", "Renamed")

    assert renamed.apis["a"].schemas["s"].definitions == {"d": ["{{Renamed}}"]}


# --- finding a secret in a text --------------------------------------------

_ASCII = ("s3cret",)
_ACCENTED = ("pässword",)


@pytest.mark.parametrize(
    ("text", "secrets", "held"),
    [
        ("s3cret", _ASCII, True),
        ("S3CRET here", _ASCII, True),
        ("abc", _ASCII, False),
        ("nothing to find", _ASCII, False),
        ("a long \u017f3cret", _ASCII, True),  # LATIN SMALL LETTER LONG S is an s in another case
        ("PÄSSWORD here", _ACCENTED, True),
        ("plain ascii text", _ACCENTED, False),
    ],
)
def test_a_text_holds_a_secret_in_any_letter_case(text: str, secrets: tuple[str, ...], held: bool) -> None:
    assert named_values._holds_secret(text, secrets) is held


def test_a_secret_written_with_another_alphabets_case_is_masked() -> None:
    assert mask_secret_text("key=\u017f3cret", _secret_config()) == "key=***"


def test_a_secret_that_is_not_ascii_does_not_disturb_other_text() -> None:
    config = _config(token=NamedValueConfig(value="pässword", secret=True))

    assert mask_secret_text("plain ascii text", config) == "plain ascii text"
    assert mask_secret_text("is PÄSSWORD", config) == "is ***"


def test_a_secret_holding_a_long_s_is_masked_where_it_was_recorded_with_a_plain_one() -> None:
    config = _config(token=NamedValueConfig(value="\u017fecretive", secret=True))

    assert mask_secret_text("is SECRETIVE", config) == "is ***"


def test_the_first_text_a_process_masks_is_masked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(named_values, "_secret_patterns_held", None)

    assert mask_secret_text("s3cret", _secret_config()) == "***"


def test_redacting_uses_the_patterns_the_walk_compiled(monkeypatch: pytest.MonkeyPatch) -> None:
    """It is the walk's deepest frame: calling out to compile would cost a level of nesting."""
    named_values._secret_patterns(_ASCII)
    monkeypatch.setattr(named_values, "_secret_patterns", None)

    assert named_values._redact("the s3cret", _ASCII) == "the ***"


# --- masking with keys -----------------------------------------------------


class _Listed(list):
    pass


def test_masking_keys_still_masks_values_that_are_not_plain_containers() -> None:
    payload = {"raw": b"s3cret", "listed": _Listed(["s3cret"])}

    assert mask_secret_data(payload, _secret_config(), keys=True) == {"raw": "***", "listed": ["***"]}


def test_a_big_dict_that_lists_other_keys_than_its_items_has_each_key_masked() -> None:
    class Disguised(dict):
        def keys(self):  # type: ignore[override]
            return ["harmless"]

    payload = Disguised({f"s3cret-{n}": n for n in range(25)})

    assert mask_secret_data(payload, _secret_config(), keys=True) == {f"***-{n}": n for n in range(25)}


def test_one_walk_keeps_one_key_memo_and_new_secrets_start_an_empty_one() -> None:
    first_walk, next_walk = ("s3cret",), ("hunter2",)
    _, memo = named_values._key_memo(first_walk)
    memo["s3cret"] = "***"

    assert named_values._key_memo(first_walk)[1] is memo
    assert named_values._key_memo(next_walk)[1] == {}


def test_a_key_that_came_before_is_not_redacted_again(monkeypatch: pytest.MonkeyPatch) -> None:
    redacted: list[str] = []
    original = named_values._redact

    def recording(text: str, secrets: tuple[str, ...]) -> str:
        redacted.append(text)
        return original(text, secrets)

    monkeypatch.setattr(named_values, "_redact", recording)

    mask_secret_data([{"name": 1}, {"name": 2}], _secret_config(), keys=True)

    assert redacted == ["name"]


def _memo_after_masking(payload: object) -> dict[str, str]:
    mask_secret_data(payload, _secret_config(), keys=True)
    assert named_values._key_memo_held is not None
    return named_values._key_memo_held[1]


def test_the_key_memo_is_bounded() -> None:
    limit = named_values._KEY_MEMO_LIMIT

    memo = _memo_after_masking([{f"k{n}": n} for n in range(limit + 5)])

    assert len(memo) == limit


def test_only_a_dict_past_the_scan_size_is_answered_by_one_scan_of_its_keys() -> None:
    size = named_values._SCAN_KEYS_FROM

    assert len(_memo_after_masking({f"k{n}": n for n in range(size)})) == size
    assert _memo_after_masking({f"k{n}": n for n in range(size + 1)}) == {}


# Accepted equivalents (mutmut keys without the `app.named_values.` prefix). Each gives the same
# output for every input; most only swap a fast path for the slower path that says the same.
# x__vault_http_client__mutmut_40: not following redirects is HTTPX's default. The argument stays
#   because a vault token must not follow one.
# x__local_vault_value__mutmut_35, 38, 39: HTTPX upper-cases the method, and header names are
#   case-insensitive.
# x_named_value_references__mutmut_8: what a liquid body leaves behind only matters to a reference
#   that spans the whole element, which no policy document holds.
# x_secret_named_value_map__mutmut_3: moves the size at which resolving is deferred by one.
# x__secret_patterns__mutmut_1, 4: compile the patterns again instead of reusing them.
# x__secret_patterns__mutmut_10, 17: a walk with no secrets returns before it reads the length.
# x__secret_patterns__mutmut_18, x__redact__mutmut_11, 13, 14: the regular expression finds what the
#   lower-cased search finds in ASCII; a substitution with nothing to replace returns the same text.
# x__redact__mutmut_34, 36: str.__getitem__ with a full slice returns an exact str itself.
# x__masked_copy__mutmut_1, x__masker__mutmut_1, 2, x__masked_dict__mutmut_2, x__masked_list__mutmut_2,
#   x__keyed_copy__mutmut_1, x__keyed_masker__mutmut_1, 2, x__keyed_dict__mutmut_17,
#   x__keyed_list__mutmut_2: the exact-type shortcuts; the isinstance route copies the same.
# x__masked_dict__mutmut_18, 20: str() of an exact str is the same str.
# x__keyed_dict__mutmut_15: a wider separator can only change a scan's answer for a secret that
#   spans two keys, and then only which way each key is redacted, not the result.
