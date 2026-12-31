from __future__ import annotations

import asyncio
import base64
import json
import time
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from fastapi import HTTPException
from jwt.algorithms import ECAlgorithm, RSAAlgorithm

from app.policy import (
    PolicyRequest,
    PolicyRuntime,
    ValidateJwt,
    _load_openid_configuration,
    parse_policies_xml,
)
from app.security import OIDCVerifier

VALIDATE_JWT_DOC = "https://learn.microsoft.com/en-us/azure/api-management/validate-jwt-policy"
ERROR_HANDLING_DOC = "https://learn.microsoft.com/en-us/azure/api-management/api-management-error-handling-policies"


def _request(token: str | None = None) -> PolicyRequest:
    return PolicyRequest(
        method="GET",
        path="/api/resource",
        query={},
        headers={"authorization": f"Bearer {token}"} if token is not None else {},
        variables={},
    )


def _runtime(client: httpx.AsyncClient, **kwargs: Any) -> PolicyRuntime:
    return PolicyRuntime(http_client=client, **kwargs)


def _run(node: ValidateJwt, request: PolicyRequest, runtime: PolicyRuntime):
    return asyncio.run(node.apply_async(request, runtime))


def _rsa_material() -> tuple[dict[str, Any], rsa.RSAPrivateKey]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk["kid"] = "rsa-kid"
    return jwk, private_key


def _signed_token(key: Any, algorithm: str, **claims: Any) -> str:
    payload = {"iss": "https://issuer.example", "aud": "api", "exp": int(time.time()) + 300, **claims}
    return jwt.encode(payload, key, algorithm=algorithm, headers={"kid": "rsa-kid"})


def _static_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(500)))


def test_validate_jwt_accepts_expression_attributes_and_resolves_them_per_request() -> None:
    """The policy allows expressions for failure status/message and evaluates them at request time.

    https://learn.microsoft.com/en-us/azure/api-management/validate-jwt-policy
    """
    document = parse_policies_xml(
        """
        <policies>
          <inbound>
            <validate-jwt header-name="Authorization"
                failed-validation-httpcode="@(418)"
                failed-validation-error-message="@('bad')">
              <issuer-signing-keys><key>c2VjcmV0</key></issuer-signing-keys>
            </validate-jwt>
          </inbound>
        </policies>
        """
    )

    client = _static_client()
    try:
        request = _request()
        response = _run(document.inbound[0], request, _runtime(client))
    finally:
        asyncio.run(client.aclose())

    assert response is not None
    assert response.status_code == 418
    assert response.body == b'{ "statusCode": 418, "message": "bad" }'


def test_validate_jwt_requires_one_token_source_and_nonempty_audiences() -> None:
    """The policy requires exactly one token source and at least one audience value.

    https://learn.microsoft.com/en-us/azure/api-management/validate-jwt-policy
    """
    with pytest.raises(HTTPException, match="exactly one"):
        parse_policies_xml(
            "<policies><inbound><validate-jwt><issuer-signing-keys><key>c2VjcmV0</key></issuer-signing-keys></validate-jwt></inbound></policies>"
        )
    with pytest.raises(HTTPException, match="at least one audience"):
        parse_policies_xml(
            '<policies><inbound><validate-jwt header-name="Authorization"><audiences /></validate-jwt></inbound></policies>'
        )


def test_validate_jwt_rejects_invalid_required_claim_match_and_decryption_keys() -> None:
    """Only `all` and `any` claim matching is documented; JWE decryption is explicitly unsupported locally.

    https://learn.microsoft.com/en-us/azure/api-management/validate-jwt-policy
    """
    with pytest.raises(HTTPException, match="match must be"):
        parse_policies_xml(
            """
            <policies><inbound><validate-jwt header-name="Authorization" require-scheme="Bearer">
              <required-claims><claim name="role" match="sometimes"><value>admin</value></claim></required-claims>
            </validate-jwt></inbound></policies>
            """
        )
    with pytest.raises(HTTPException, match="decryption-keys.*unsupported"):
        parse_policies_xml(
            """
            <policies><inbound><validate-jwt header-name="Authorization" require-scheme="Bearer">
              <decryption-keys><key>c2VjcmV0</key></decryption-keys>
            </validate-jwt></inbound></policies>
            """
        )


def test_validate_jwt_accepts_base64_symmetric_key_and_unsigned_only_when_disabled() -> None:
    """Inline Base64 signing keys validate symmetric tokens, while unsigned tokens require an explicit opt-out.

    https://learn.microsoft.com/en-us/azure/api-management/validate-jwt-policy
    """
    secret = b"a sufficiently long local test secret"
    signed = _signed_token(secret, "HS256")
    unsigned = jwt.encode(
        {"iss": "https://issuer.example", "aud": "api", "exp": int(time.time()) + 300},
        None,
        algorithm="none",
    )
    client = _static_client()
    try:
        signed_node = parse_policies_xml(
            """
            <policies><inbound><validate-jwt header-name="Authorization" require-scheme="Bearer">
              <issuer-signing-keys><key>YSBzdWZmaWNpZW50bHkgbG9uZyBsb2NhbCB0ZXN0IHNlY3JldA==</key></issuer-signing-keys>
            </validate-jwt></inbound></policies>
            """
        ).inbound[0]
        unsigned_node = parse_policies_xml(
            """
            <policies><inbound><validate-jwt header-name="Authorization" require-scheme="Bearer" require-signed-tokens="false">
            </validate-jwt></inbound></policies>
            """
        ).inbound[0]
        default_node = parse_policies_xml(
            """
            <policies><inbound><validate-jwt header-name="Authorization" require-scheme="Bearer">
            </validate-jwt></inbound></policies>
            """
        ).inbound[0]
        signed_result = _run(signed_node, _request(signed), _runtime(client))
        unsigned_result = _run(unsigned_node, _request(unsigned), _runtime(client))
        default_unsigned_result = _run(default_node, _request(unsigned), _runtime(client))
    finally:
        asyncio.run(client.aclose())

    assert signed_result is None
    assert unsigned_result is None
    assert default_unsigned_result is not None


def test_validate_jwt_uses_clock_skew_for_expiration_and_not_before() -> None:
    """The documented clock skew is applied as leeway to expiration and not-before validation.

    https://learn.microsoft.com/en-us/azure/api-management/validate-jwt-policy
    """
    jwk, private_key = _rsa_material()
    now = int(time.time())
    token = _signed_token(private_key, "RS256", exp=now - 30, nbf=now + 30)
    document = parse_policies_xml(
        f"""
        <policies><inbound><validate-jwt header-name="Authorization" require-scheme="Bearer" clock-skew="60">
          <issuer-signing-keys><key id="rsa-kid" n="{jwk["n"]}" e="{jwk["e"]}" /></issuer-signing-keys>
        </validate-jwt></inbound></policies>
        """
    )

    client = _static_client()
    try:
        result = _run(document.inbound[0], _request(token), _runtime(client))
    finally:
        asyncio.run(client.aclose())

    assert result is None


def test_validate_jwt_supports_rsa_n_e_and_rejects_rs384() -> None:
    """The documented asymmetric algorithm set uses RSA n/e keys and excludes RS384.

    https://learn.microsoft.com/en-us/azure/api-management/validate-jwt-policy
    """
    jwk, private_key = _rsa_material()
    token = _signed_token(private_key, "RS256")
    rs384 = _signed_token(private_key, "RS384")
    document = parse_policies_xml(
        f"""
        <policies><inbound><validate-jwt header-name="Authorization" require-scheme="Bearer">
          <issuer-signing-keys><key id="rsa-kid" n="{jwk["n"]}" e="{jwk["e"]}" /></issuer-signing-keys>
        </validate-jwt></inbound></policies>
        """
    )
    client = _static_client()
    try:
        valid = _run(document.inbound[0], _request(token), _runtime(client))
        rejected = _run(document.inbound[0], _request(rs384), _runtime(client))
    finally:
        asyncio.run(client.aclose())

    assert valid is None
    assert rejected is not None
    assert rejected.status_code == 401


def test_validate_jwt_records_documented_failure_reasons() -> None:
    """JWT refusal reasons are the predefined values exposed through context.LastError.

    https://learn.microsoft.com/en-us/azure/api-management/api-management-error-handling-policies
    """
    document = parse_policies_xml(
        """
        <policies><inbound><validate-jwt header-name="Authorization" require-scheme="Bearer">
          <issuer-signing-keys><key>c2VjcmV0</key></issuer-signing-keys>
        </validate-jwt></inbound></policies>
        """
    )
    client = _static_client()
    try:
        request = _request()
        result = _run(document.inbound[0], request, _runtime(client))
    finally:
        asyncio.run(client.aclose())

    assert result is not None
    assert result.body == b'{ "statusCode": 401, "message": "JWT not present." }'
    assert request.variables["_policy_error_reason"] == "TokenNotPresent"


def test_validate_azure_ad_token_names_azure_ad_when_the_token_is_missing() -> None:
    """A live Developer-tier gateway answered with this body on 2026-12-04; validate-jwt's ends with a full stop."""
    tenant = "00000000-0000-0000-0000-000000000000"
    document = parse_policies_xml(
        f"""
        <policies><inbound><validate-azure-ad-token tenant-id="{tenant}">
          <client-application-ids><application-id>{tenant}</application-id></client-application-ids>
        </validate-azure-ad-token></inbound></policies>
        """
    )
    client = _static_client()
    try:
        request = _request()
        result = _run(document.inbound[0], request, _runtime(client))
        custom = parse_policies_xml(
            f"""
            <policies><inbound>
              <validate-azure-ad-token tenant-id="{tenant}" failed-validation-error-message="No token" />
            </inbound></policies>
            """
        )
        overridden = _run(custom.inbound[0], _request(), _runtime(client))
    finally:
        asyncio.run(client.aclose())

    assert result is not None
    assert result.status_code == 401
    assert result.body == b'{ "statusCode": 401, "message": "Azure AD JWT not present" }'
    assert request.variables["_policy_error_reason"] == "TokenNotPresent"
    assert overridden is not None
    assert overridden.body == b'{ "statusCode": 401, "message": "No token" }'


def test_openid_configuration_cache_is_shared_for_one_hour() -> None:
    """APIM caches OpenID configuration and JWKS for one hour.

    https://learn.microsoft.com/en-us/azure/api-management/validate-jwt-policy
    """
    calls: list[str] = []
    cache: dict[str, Any] = {}
    current = [1000.0]

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if request.url.path.endswith("config"):
            return httpx.Response(
                200, json={"issuer": "https://issuer.example", "jwks_uri": "https://issuer.example/jwks"}
            )
        return httpx.Response(200, json={"keys": []})

    async def load() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await _load_openid_configuration(
                "https://issuer.example/config",
                _runtime(client, openid_cache=cache, clock=lambda: current[0]),
            )
            current[0] += 3599
            await _load_openid_configuration(
                "https://issuer.example/config",
                _runtime(client, openid_cache=cache, clock=lambda: current[0]),
            )
            current[0] += 2
            await _load_openid_configuration(
                "https://issuer.example/config",
                _runtime(client, openid_cache=cache, clock=lambda: current[0]),
            )

    asyncio.run(load())
    assert calls == [
        "https://issuer.example/config",
        "https://issuer.example/jwks",
        "https://issuer.example/config",
        "https://issuer.example/jwks",
    ]


def _padded(part: bytes) -> bytes:
    return base64.urlsafe_b64encode(part)


def test_a_correctly_signed_token_may_keep_its_base64_padding() -> None:
    """RFC 7515 leaves the `=` padding out; PyJWT 2.15 takes a token that has it. Not checked against a live gateway."""
    jwk, private_key = _rsa_material()
    verifier = OIDCVerifier("https://issuer.example", "api", jwks_uri=None, jwks={"keys": [jwk]})
    policy = parse_policies_xml(
        '<policies><inbound><validate-jwt header-name="Authorization" require-scheme="Bearer"><issuer-signing-keys>'
        f'<key n="{jwk["n"]}" e="{jwk["e"]}" id="rsa-kid" /></issuer-signing-keys></validate-jwt></inbound></policies>'
    ).inbound[0]
    claims = {"iss": "https://issuer.example", "aud": "api", "exp": int(time.time()) + 300, "sub": "someone"}
    head = _padded(json.dumps({"alg": "RS256", "kid": "rsa-kid"}).encode())
    for filler in ("", "x", "xx"):
        body = _padded(json.dumps({**claims, "filler": filler}).encode())
        signature = private_key.sign(head + b"." + body, padding.PKCS1v15(), hashes.SHA256())
        token = b".".join([head, body, _padded(signature)]).decode()
        assert token.endswith("=")
        assert verifier.decode(token)["sub"] == "someone"

        altered = b".".join([head, body, _padded(signature[:-1] + bytes([signature[-1] ^ 1]))]).decode()
        with pytest.raises(HTTPException):
            verifier.decode(altered)

        async def answers(*tokens: str) -> list[Any]:
            async with _static_client() as client:
                return [await policy.apply_async(_request(each), _runtime(client)) for each in tokens]

        accepted, refused = asyncio.run(answers(token, altered))
        assert accepted is None
        assert refused is not None and refused.status_code == 401


def test_config_oidc_verifier_selects_ec_algorithm_and_rejects_rs384() -> None:
    """OIDC verification supports the documented EC algorithm and rejects RS384.

    https://learn.microsoft.com/en-us/azure/api-management/validate-jwt-policy
    """
    private_key = ec.generate_private_key(ec.SECP256R1())
    jwk = json.loads(ECAlgorithm.to_jwk(private_key.public_key()))
    jwk["kid"] = "ec-kid"
    token = jwt.encode(
        {"iss": "https://issuer.example", "aud": "api", "exp": int(time.time()) + 300},
        private_key,
        algorithm="ES256",
        headers={"kid": "ec-kid"},
    )
    verifier = OIDCVerifier(
        "https://issuer.example",
        "api",
        jwks_uri=None,
        jwks={"keys": [jwk]},
    )

    assert verifier.decode(token)["aud"] == "api"
    rsa_private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with pytest.raises(HTTPException):
        verifier.decode(_signed_token(rsa_private_key, "RS384"))


def _validate(policy: str, token: str, *, header: str | None = None, handler: Any = None, **runtime: Any) -> Any:
    """The refusal of one token, or None when the policy lets it through."""
    node = parse_policies_xml(f"<policies><inbound>{policy}</inbound></policies>").inbound[0]
    request = _request(token)
    if header is not None:
        request.headers["authorization"] = header

    async def run() -> Any:
        answer = handler or (lambda request: httpx.Response(500))
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            return await node.apply_async(request, _runtime(client, **runtime))

    return asyncio.run(run())


_SECRET = b"0123456789abcdef0123456789abcdef"
_KEY = f"<issuer-signing-keys><key>{base64.b64encode(_SECRET).decode()}</key></issuer-signing-keys>"


def _discovery(*keys: dict[str, Any], issuer: str = "https://issuer.example") -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("jwks"):
            return httpx.Response(200, json={"keys": list(keys)})
        return httpx.Response(200, json={"issuer": issuer, "jwks_uri": "https://issuer.example/jwks"})

    return handler


@pytest.mark.parametrize("scheme", ["Bearer ", "bearer ", ""])
def test_authorization_is_read_with_or_without_its_scheme(scheme: str) -> None:
    """Microsoft's Entra examples name only header-name="Authorization", and callers send "Bearer <token>"."""
    token = _signed_token(_SECRET, "HS256")
    policy = f'<validate-jwt header-name="Authorization">{_KEY}</validate-jwt>'
    assert _validate(policy, token, header=scheme + token) is None


@pytest.mark.parametrize(
    ("claim", "wanted", "passes"),
    [(True, "true", True), (True, "True", False), (False, "false", True), ({"a": 1}, '{"a":1}', True), (7, "7", True)],
)
def test_a_claim_that_is_not_text_is_compared_as_dotnet_writes_it(claim: Any, wanted: str, passes: bool) -> None:
    policy = (
        f'<validate-jwt header-name="Authorization">{_KEY}<required-claims><claim name="c">'
        f"<value>{wanted}</value></claim></required-claims></validate-jwt>"
    )
    refusal = _validate(policy, _signed_token(_SECRET, "HS256", c=claim))
    assert (refusal is None) is passes


def test_what_dotnet_does_not_check_is_not_refused() -> None:
    policy = f'<validate-jwt header-name="Authorization">{_KEY}</validate-jwt>'
    assert _validate(policy, _signed_token(_SECRET, "HS256", iat=int(time.time()) + 600)) is None
    token = jwt.api_jws.encode(
        json.dumps({"sub": 5, "jti": 6, "exp": int(time.time()) + 300}).encode(), _SECRET, algorithm="HS256"
    )
    assert _validate(policy, token) is None


def test_a_token_whose_algorithm_does_not_fit_the_key_is_refused_not_an_error() -> None:
    jwk, _key = _rsa_material()
    policy = (
        '<validate-jwt header-name="Authorization"><openid-config url="https://issuer.example/config" /></validate-jwt>'
    )
    refusal = _validate(policy, _signed_token(_SECRET, "HS256"), handler=_discovery(jwk))
    assert refusal is not None and refusal.status_code == 401
    with pytest.raises(HTTPException) as raised:
        OIDCVerifier("https://issuer.example", "api", jwks_uri=None, jwks={"keys": [jwk]}).decode(
            _signed_token(_SECRET, "HS256")
        )
    assert raised.value.status_code == 401


def test_a_token_without_kid_is_tried_against_every_key_that_could_sign_it() -> None:
    jwk, key = _rsa_material()
    curve = json.loads(ECAlgorithm.to_jwk(ec.generate_private_key(ec.SECP256R1()).public_key())) | {"kid": "ec"}
    token = jwt.encode({"iss": "https://issuer.example", "exp": int(time.time()) + 300}, key, algorithm="RS256")
    policy = (
        '<validate-jwt header-name="Authorization"><openid-config url="https://issuer.example/config" /></validate-jwt>'
    )
    handler = _discovery({"kty": "OKP", "crv": "Ed25519", "x": "AA", "kid": "ed"}, curve, jwk)
    assert _validate(policy, token, handler=handler) is None


def test_an_expired_token_is_called_expired_when_other_keys_follow() -> None:
    other = "<key>b3RoZXItb3RoZXItb3RoZXItb3RoZXItb3RoZXItb3RoZXI=</key>"
    keys = _KEY.replace("</issuer-signing-keys>", f"{other}</issuer-signing-keys>")
    policy = f'<validate-jwt header-name="Authorization">{keys}</validate-jwt>'
    refusal = _validate(policy, _signed_token(_SECRET, "HS256", exp=int(time.time()) - 900))
    assert refusal is not None
    assert b"expired" in refusal.body.lower() or b"lifetime" in refusal.body.lower()


def test_signing_keys_and_openid_config_together_both_count() -> None:
    jwk, key = _rsa_material()
    policy = (
        '<validate-jwt header-name="Authorization"><openid-config url="https://issuer.example/config" />'
        f"{_KEY}</validate-jwt>"
    )
    for token in (_signed_token(key, "RS256"), _signed_token(_SECRET, "HS256")):
        assert _validate(policy, token, handler=_discovery(jwk)) is None
    refusal = _validate(policy, _signed_token(_SECRET, "HS256", iss="https://other.example"), handler=_discovery(jwk))
    assert refusal is not None and refusal.status_code == 401


def test_a_new_signing_key_is_fetched_at_most_every_five_minutes() -> None:
    """https://learn.microsoft.com/en-us/azure/api-management/validate-jwt-policy"""
    old, old_key = _rsa_material()
    new, new_key = _rsa_material()
    new["kid"] = "new"
    served, now, cache = [old], [1000.0], {}
    up = [True]

    def handler(request: httpx.Request) -> httpx.Response:
        return _discovery(*served)(request) if up[0] else httpx.Response(503)

    policy = (
        '<validate-jwt header-name="Authorization"><openid-config url="https://issuer.example/config" /></validate-jwt>'
    )

    def refused(key: Any, kid: str) -> bool:
        claims = {"iss": "https://issuer.example", "exp": int(time.time()) + 300}
        token = jwt.encode(claims, key, algorithm="RS256", headers={"kid": kid})
        return _validate(policy, token, handler=handler, openid_cache=cache, clock=lambda: now[0]) is not None

    assert not refused(old_key, "rsa-kid")
    served[:] = [new]
    now[0] += 299
    assert refused(new_key, "new")
    now[0] += 1
    up[0] = False  # a provider that is down does not cost the keys already held
    assert refused(new_key, "new")
    assert not refused(old_key, "rsa-kid")
    up[0] = True
    now[0] += 299
    assert refused(new_key, "new")
    now[0] += 1
    assert not refused(new_key, "new")


_FROM_CONFIG = (
    '<validate-jwt header-name="Authorization"><openid-config url="https://issuer.example/config" /></validate-jwt>'
)


def test_a_failed_fetch_is_not_tried_again_for_five_minutes() -> None:
    """https://learn.microsoft.com/en-us/azure/api-management/validate-jwt-policy#elements"""
    jwk, key = _rsa_material()
    token = _signed_token(key, "RS256")
    calls, now, cache, up = [], [1000.0], {}, [False]

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return _discovery(jwk)(request) if up[0] else httpx.Response(503)

    def passes() -> bool:
        return _validate(_FROM_CONFIG, token, handler=handler, openid_cache=cache, clock=lambda: now[0]) is None

    assert not passes()
    up[0] = True
    now[0] += 299
    assert not passes()
    assert calls == ["/config"]
    now[0] += 1
    assert passes()


@pytest.mark.parametrize("fails_for", [1, 299, 900, 86_400])
def test_the_keys_held_stay_in_use_while_the_endpoint_fails(fails_for: int) -> None:
    """https://learn.microsoft.com/en-us/azure/api-management/validate-jwt-policy#elements"""
    old, old_key = _rsa_material()
    new, new_key = _rsa_material()
    new["kid"] = "new"
    served, now, cache, up, fetches = [old], [1000.0], {}, [True], [0]

    def handler(request: httpx.Request) -> httpx.Response:
        fetches[0] += request.url.path == "/config"
        return _discovery(*served)(request) if up[0] else httpx.Response(503)

    def passes(key: Any, kid: str) -> bool:
        claims = {"iss": "https://issuer.example", "exp": int(time.time()) + 300}
        token = jwt.encode(claims, key, algorithm="RS256", headers={"kid": kid})
        return _validate(_FROM_CONFIG, token, handler=handler, openid_cache=cache, clock=lambda: now[0]) is None

    assert passes(old_key, "rsa-kid")
    now[0] += 3600
    failed_at = now[0]
    up[0] = False
    assert passes(old_key, "rsa-kid")
    assert not passes(new_key, "new")
    while now[0] < failed_at + fails_for:
        now[0] = min(now[0] + 150, failed_at + fails_for)
        assert passes(old_key, "rsa-kid")
    assert fetches[0] == 2 + fails_for // 300

    # Once the endpoint is read again, a key it no longer lists stops working.
    up[0] = True
    served[:] = [new]
    now[0] += 300
    assert not passes(old_key, "rsa-kid")
    assert passes(new_key, "new")


@pytest.mark.parametrize("dead", [httpx.Response(503), httpx.Response(200, html="<html>Sign in</html>"), None])
@pytest.mark.parametrize("dead_first", [True, False])
@pytest.mark.parametrize("inline", [True, False])
def test_an_unreadable_endpoint_does_not_cost_the_other_sources(
    inline: bool, dead_first: bool, dead: httpx.Response | None
) -> None:
    jwk, key = _rsa_material()
    _other, other_key = _rsa_material()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host != "dead.example":
            return _discovery(jwk)(request)
        if dead is None:
            raise httpx.ConnectError("unreachable", request=request)
        return dead

    urls = (
        ["https://dead.example/config"] if inline else ["https://dead.example/config", "https://issuer.example/config"]
    )
    configs = "".join(f'<openid-config url="{url}" />' for url in (urls if dead_first else reversed(urls)))
    # The dead endpoint cannot say who the issuer is, so with the inline key the policy does.
    given = f"{_KEY}<issuers><issuer>https://issuer.example</issuer></issuers>" if inline else ""
    policy = f'<validate-jwt header-name="Authorization">{configs}{given}</validate-jwt>'
    good, algorithm = (_SECRET, "HS256") if inline else (key, "RS256")
    assert _validate(policy, _signed_token(good, algorithm), handler=handler) is None

    wrong = b"x" * 32 if inline else other_key
    for unverified in (_signed_token(wrong, algorithm), _signed_token(good, algorithm, exp=int(time.time()) - 900)):
        refusal = _validate(policy, unverified, handler=handler)
        assert refusal is not None and refusal.status_code == 401
    assert b"expired" in refusal.body.lower()


_LIVE = '<openid-config url="https://issuer.example/config" />'
_DEAD = '<openid-config url="https://dead.example/config" />'


@pytest.mark.parametrize(
    ("configs", "issuers", "known"),
    [
        (_DEAD, "", False),
        (_DEAD, "https://issuer.example", True),
        (_DEAD, "https://named.example", False),
        (_DEAD + _LIVE, "", True),
        (_LIVE + _DEAD, "", True),
        (_DEAD + _LIVE, "https://named.example", False),
        (_LIVE + _DEAD, "https://named.example", False),
    ],
)
def test_an_inline_key_needs_an_issuer_that_is_known(configs: str, issuers: str, known: bool) -> None:
    """An endpoint that has never been read has not said which issuer it stands for."""
    jwk, _key = _rsa_material()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503) if request.url.host == "dead.example" else _discovery(jwk)(request)

    named = f"<issuers><issuer>{issuers}</issuer></issuers>" if issuers else ""
    policy = f'<validate-jwt header-name="Authorization">{configs}{_KEY}{named}</validate-jwt>'
    refusal = _validate(policy, _signed_token(_SECRET, "HS256"), handler=handler)
    assert (refusal is None) == known
    assert known or refusal.status_code == 401
    other = _validate(policy, _signed_token(_SECRET, "HS256", iss="https://other.example"), handler=handler)
    assert other is not None and other.status_code == 401


_UNREAD = "The OpenID configuration at https://dead.example/config could not be read."


@pytest.mark.parametrize(
    ("configs", "issuer", "why"),
    [
        (_DEAD, "https://issuer.example", _UNREAD),
        (_DEAD + _LIVE, "https://issuer.example", _UNREAD),
        (_LIVE + _DEAD, "https://issuer.example", _UNREAD),
        (_LIVE, None, "The OpenID configuration names no issuer."),
    ],
)
def test_the_trace_says_why_the_issuer_is_not_known(configs: str, issuer: str | None, why: str) -> None:
    jwk, _key = _rsa_material()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503) if request.url.host == "dead.example" else _names(issuer, jwk)(request)

    policy = f"<policies><inbound><validate-jwt header-name='Authorization'>{configs}{_KEY}</validate-jwt></inbound></policies>"
    request = _request(_signed_token(_SECRET, "HS256", iss="https://other.example"))

    async def run() -> Any:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await parse_policies_xml(policy).inbound[0].apply_async(request, _runtime(client))

    assert asyncio.run(run()).status_code == 401
    assert request.variables["_policy_error_reason"] == "TokenInvalidIssuer"
    assert request.variables["_policy_error_detail"] == f"The issuer 'https://other.example' is not known: {why}"


@pytest.mark.parametrize("configs", [_LIVE, _DEAD + _LIVE, _LIVE + _DEAD])
def test_an_issuer_already_learnt_stays_in_use_while_the_endpoint_fails(configs: str) -> None:
    jwk, _key = _rsa_material()
    policy = f'<validate-jwt header-name="Authorization">{configs}{_KEY}</validate-jwt>'
    now, cache, up = [1000.0], {}, [True]

    def handler(request: httpx.Request) -> httpx.Response:
        live = up[0] and request.url.host != "dead.example"
        return _discovery(jwk)(request) if live else httpx.Response(503)

    def passes(issuer: str) -> bool:
        token = _signed_token(_SECRET, "HS256", iss=issuer)
        return _validate(policy, token, handler=handler, openid_cache=cache, clock=lambda: now[0]) is None

    assert passes("https://issuer.example")
    up[0] = False
    for later in (3600, 300, 86_400):
        now[0] += later
        assert passes("https://issuer.example")
        assert not passes("https://other.example")


# None leaves the member out; the rest are not text, or empty.
_NOT_ISSUERS = [None, "", 5, True, ["https://issuer.example"], {"name": "https://issuer.example"}]


def _names(issuer: Any, jwk: dict[str, Any]) -> Any:
    """An endpoint whose metadata gives this issuer; None leaves the member out."""
    metadata = {"jwks_uri": "https://issuer.example/jwks", **({} if issuer is None else {"issuer": issuer})}
    return lambda request: httpx.Response(200, json={"keys": [jwk]} if request.url.path == "/jwks" else metadata)


@pytest.mark.parametrize("unnamed", _NOT_ISSUERS)
@pytest.mark.parametrize("inline", [True, False])
def test_an_endpoint_that_names_no_issuer_makes_none_known(inline: bool, unnamed: Any) -> None:
    """https://openid.net/specs/openid-connect-discovery-1_0.html#ProviderMetadata requires the member."""
    jwk, key = _rsa_material()
    signing = (_SECRET, "HS256") if inline else (key, "RS256")
    start = f'<validate-jwt header-name="Authorization">{_LIVE}{_KEY if inline else ""}'
    unknown = f"{start}</validate-jwt>"
    named = f"{start}<issuers><issuer>https://issuer.example</issuer></issuers></validate-jwt>"
    nameless = jwt.encode({"exp": int(time.time()) + 300}, signing[0], algorithm=signing[1])
    issuers = ("https://issuer.example", "https://other.example", "", str(unnamed))
    for token in (nameless, *(_signed_token(*signing, iss=issuer) for issuer in issuers)):
        refusal = _validate(unknown, token, handler=_names(unnamed, jwk))
        assert refusal is not None and refusal.status_code == 401
    assert _validate(named, _signed_token(*signing), handler=_names(unnamed, jwk)) is None


@pytest.mark.parametrize("unnamed", _NOT_ISSUERS)
@pytest.mark.parametrize("inline", [True, False])
def test_a_refresh_that_names_no_issuer_keeps_the_one_learnt(inline: bool, unnamed: Any) -> None:
    jwk, key = _rsa_material()
    signing = (_SECRET, "HS256") if inline else (key, "RS256")
    policy = f'<validate-jwt header-name="Authorization">{_LIVE}{_KEY if inline else ""}</validate-jwt>'
    now, cache, names = [1000.0], {}, ["https://issuer.example"]

    def passes(issuer: str) -> bool:
        token = _signed_token(*signing, iss=issuer)
        handler = _names(names[0], jwk)
        return _validate(policy, token, handler=handler, openid_cache=cache, clock=lambda: now[0]) is None

    assert passes("https://issuer.example")
    for names[0] in (unnamed, unnamed):
        now[0] += 3600
        assert passes("https://issuer.example")
        assert not passes("https://other.example")
        assert not passes(str(unnamed))
    # A refresh that names another issuer replaces it.
    names[0] = "https://other.example"
    now[0] += 3600
    assert passes("https://other.example")
    assert not passes("https://issuer.example")


@pytest.mark.parametrize("reply", [{"error": "x"}, {}, {"keys": None}, {"keys": 5}, []])
@pytest.mark.parametrize("headers", [{"kid": "rsa-kid"}, None])
def test_a_reply_that_is_not_a_key_set_keeps_the_keys_held(headers: dict[str, str] | None, reply: Any) -> None:
    jwk, key = _rsa_material()
    claims = {"iss": "https://issuer.example", "exp": int(time.time()) + 300}
    token = jwt.encode(claims, key, algorithm="RS256", headers=headers)
    now, cache, served = [1000.0], {}, [{"keys": [jwk]}]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=served[0]) if request.url.path == "/jwks" else _discovery()(request)

    def passes() -> bool:
        return _validate(_FROM_CONFIG, token, handler=handler, openid_cache=cache, clock=lambda: now[0]) is None

    assert passes()
    served[0] = reply
    for later in (3600, 10, 300):
        now[0] += later
        assert passes()
    # A key set that is read and empty does replace the keys held.
    served[0] = {"keys": []}
    now[0] += 300
    assert not passes()


def test_requests_that_arrive_together_share_one_fetch() -> None:
    jwk, _key = _rsa_material()
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        await asyncio.sleep(0)
        return _discovery(jwk)(request)

    async def run() -> list[Any]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            runtime = _runtime(client)
            loads = [_load_openid_configuration("https://issuer.example/config", runtime) for _ in range(5)]
            return await asyncio.gather(*loads)

    assert all(jwks == {"keys": [jwk]} for _metadata, jwks in asyncio.run(run()))
    assert calls == ["/config", "/jwks"]


@pytest.mark.parametrize(
    "replies",
    [
        {"/config": httpx.Response(200, html="<html>Sign in</html>")},
        {"/config": httpx.Response(200, content=b"\xff\xfe")},
        {"/config": httpx.Response(200, json=["jwks_uri"])},
        {"/config": httpx.Response(200, json={"issuer": "https://issuer.example"})},
        {"/config": httpx.Response(200, json={"issuer": "https://issuer.example", "jwks_uri": "https://[broken"})},
        {"/config": httpx.Response(503)},
        {"/jwks": httpx.Response(200, html="<html>Sign in</html>")},
        {"/jwks": httpx.Response(200, json=[])},
        {"/jwks": httpx.Response(200, json={"keys": 5})},
        {"/jwks": httpx.Response(200, json={"keys": None})},
        {"/jwks": httpx.Response(200, json={"error": "x"})},
        {"/jwks": httpx.Response(200, json={})},
        {"/jwks": httpx.Response(404)},
    ],
)
def test_an_endpoint_that_cannot_be_read_refuses_the_token(replies: dict[str, httpx.Response]) -> None:
    jwk, key = _rsa_material()
    refusal = _validate(
        _FROM_CONFIG,
        _signed_token(key, "RS256"),
        handler=lambda request: replies.get(request.url.path) or _discovery(jwk)(request),
    )
    assert refusal is not None and refusal.status_code == 401
    assert json.loads(refusal.body)["statusCode"] == 401


@pytest.mark.parametrize(
    "unusable",
    [
        {"kty": "RSA", "n": "AA"},
        {"kty": "RSA", "n": 5, "e": "AQAB"},
        {"kty": "RSA", "n": "", "e": ""},
        {"kty": "EC", "crv": "P-256", "x": "AA", "y": "AA"},
        {"kty": "EC", "crv": "none"},
        {"kty": "oct"},
        {"kty": "OKP", "crv": "Ed25519", "x": "AA"},
        {"kty": ["RSA"]},
        {},
    ],
)
@pytest.mark.parametrize("kid", ["rsa-kid", "other"])
def test_a_key_that_cannot_be_used_does_not_cost_the_others(unusable: dict[str, Any], kid: str) -> None:
    jwk, key = _rsa_material()
    broken = {**unusable, "kid": kid}
    claims = {"iss": "https://issuer.example", "exp": int(time.time()) + 300}
    for headers in ({"kid": "rsa-kid"}, None):
        token = jwt.encode(claims, key, algorithm="RS256", headers=headers)
        assert _validate(_FROM_CONFIG, token, handler=_discovery(broken, jwk)) is None
    refusal = _validate(_FROM_CONFIG, _signed_token(key, "RS256"), handler=_discovery(broken))
    assert refusal is not None and refusal.status_code == 401


@pytest.mark.parametrize("empty", ["<issuers />", "<required-claims />", "<issuers><issuer /></issuers>"])
def test_a_list_that_would_check_nothing_is_refused(empty: str) -> None:
    with pytest.raises(HTTPException, match="at least one"):
        parse_policies_xml(
            f'<policies><inbound><validate-jwt header-name="Authorization">{_KEY}{empty}</validate-jwt></inbound></policies>'
        )


def test_an_empty_claim_value_matches_only_an_empty_claim() -> None:
    policy = (
        f'<validate-jwt header-name="Authorization">{_KEY}<required-claims><claim name="role"><value></value></claim>'
        "</required-claims></validate-jwt>"
    )
    assert _validate(policy, _signed_token(_SECRET, "HS256", role="admin")) is not None
    assert _validate(policy, _signed_token(_SECRET, "HS256")) is not None
    assert _validate(policy, _signed_token(_SECRET, "HS256", role="")) is None


def test_the_policys_jwt_holds_only_the_tokens_claims() -> None:
    jwk, key = _rsa_material()
    node = parse_policies_xml(
        '<policies><inbound><validate-jwt header-name="Authorization" output-token-variable-name="jwt">'
        '<openid-config url="https://issuer.example/config" validate-connectivity="false" /></validate-jwt></inbound></policies>'
    ).inbound[0]
    request = _request(_signed_token(key, "RS256", admin=True))

    async def run() -> Any:
        async with httpx.AsyncClient(transport=httpx.MockTransport(_discovery(jwk))) as client:
            return await node.apply_async(request, _runtime(client))

    assert asyncio.run(run()) is None
    claims = request.policy_variables["jwt"].Claims
    assert set(claims.keys()) == {"iss", "aud", "exp", "admin"}
    assert list(claims["admin"]) == ["true"]
