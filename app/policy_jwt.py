"""The token validation policies: validate-jwt and validate-azure-ad-token, with their parsers."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from xml.etree.ElementTree import Element

import jwt
from fastapi import HTTPException
from jwt.algorithms import ECAlgorithm, HMACAlgorithm, RSAAlgorithm
from jwt.exceptions import (
    ExpiredSignatureError,
    ImmatureSignatureError,
    InvalidSignatureError,
    InvalidTokenError,
    MissingRequiredClaimError,
)

from app.apim_expr import JwtValue
from app.policy_model import PolicyNode, PolicyRequest, PolicyRuntime, ResponseSpec
from app.policy_values import (
    _json_error_response,
    _nonnegative_policy_int,
    _policy_bool,
    _policy_int,
    _record_jwt_validation,
    _record_variable_write,
    _text_or_empty,
    render_policy_value,
)


@dataclass(frozen=True)
class RequiredClaim:
    name: str
    values: list[str]
    match: str = "all"
    separator: str | None = None


@dataclass(frozen=True)
class IssuerSigningKey:
    """A signing key supplied directly by the validate-jwt policy."""

    key_id: str | None
    key: Any


class _JwtValidationError(Exception):
    """A refusal: `detail` is LastError.Message, `public` the default text for the caller."""

    def __init__(self, reason: str, detail: str, public: str | None = None):
        super().__init__(detail)
        self.reason = reason
        self.detail = detail
        self.public = public or detail


def _dotnet_time(moment: datetime) -> str:
    """A UTC time as .NET's invariant culture writes it: 12/5/2026 4:55:50 PM."""
    hour = moment.hour % 12 or 12
    half = "AM" if moment.hour < 12 else "PM"
    return f"{moment.month}/{moment.day}/{moment.year} {hour}:{moment.minute:02d}:{moment.second:02d} {half}"


def _unverified_claims(token: str) -> dict[str, Any]:
    try:
        return jwt.decode(token, options={"verify_signature": False})
    except InvalidTokenError:
        return {}


# LastError.Message as a live gateway gave it (tests/fixtures/azure_capture/traces.jsonl):
# the text of the Microsoft.IdentityModel exception.
_JWT_TOKEN_TYPE = "System.IdentityModel.Tokens.Jwt.JwtSecurityToken"


def _expired_token_error(token: str) -> _JwtValidationError:
    expires = datetime.fromtimestamp(float(_unverified_claims(token).get("exp") or 0), UTC)
    detail = (
        f"IDX10223: Lifetime validation failed. The token is expired. ValidTo (UTC): '{_dotnet_time(expires)}', "
        f"Current time (UTC): '{_dotnet_time(datetime.now(UTC))}'."
    )
    return _JwtValidationError("TokenExpired", detail, "Token expired")


def _token_error(exc: InvalidTokenError) -> _JwtValidationError:
    if isinstance(exc, MissingRequiredClaimError) and exc.claim == "exp":
        detail = (
            "IDX10225: Lifetime validation failed. The token is missing an Expiration Time. "
            f"Tokentype: '{_JWT_TOKEN_TYPE}'."
        )
        return _JwtValidationError("TokenNoExpiration", detail, str(exc))
    return _JwtValidationError("JwtInvalid", str(exc))


def _key_not_found_error(keys: list[Any]) -> _JwtValidationError:
    """A token without a kid whose signature no key verified."""
    tried = ""
    if len(keys) == 1 and isinstance(keys[0], bytes):
        encoded = base64.urlsafe_b64encode(keys[0]).rstrip(b"=").decode()
        thumbprint = hashlib.sha256(f'{{"k":"{encoded}","kty":"oct"}}'.encode()).digest()
        internal_id = base64.urlsafe_b64encode(thumbprint).rstrip(b"=").decode()
        tried = (
            f" Keys tried: 'Microsoft.IdentityModel.Tokens.SymmetricSecurityKey, KeyId: '', InternalId: '{internal_id}'.'.\n"
            "Number of keys in TokenValidationParameters: '1'. \nNumber of keys in Configuration: '0'.\n"
            f"Exceptions caught:\n ''.\ntoken: 'hidden'{_JWT_TOKEN_TYPE}' is hidden. For more details, see "
            "https://aka.ms/IdentityModel/SecurityArtifactLogging.]'. See https://aka.ms/IDX10503 for details."
        )
    detail = f"IDX10517: Signature validation failed. The token's kid is missing.{tried}"
    return _JwtValidationError("TokenSignatureKeyNotFound", detail, "Signature validation failed")


_SUPPORTED_JWT_ALGORITHMS = frozenset({"HS256", "HS384", "HS512", "PS256", "RS256", "RS512", "ES256"})


# The Learn error table gives exact text for a missing token, but describes most
# other defaults as library detail plus "Access denied."; keep those defaults
# stable while exposing the library detail through LastError.
_DEFAULT_JWT_FAILURE_MESSAGES = {
    "TokenNotPresent": "JWT not present.",
    "TokenSignatureInvalid": "Signature validation failed. Access denied.",
    "TokenInvalidAudience": "Invalid audience. Access denied.",
    "TokenInvalidIssuer": "Invalid issuer. Access denied.",
    "TokenExpired": "Token expired. Access denied.",
    "TokenSignatureKeyNotFound": "Signature key was not resolved by id. Access denied.",
    "TokenClaimNotFound": "JWT is missing the following claims: Access denied.",
    "TokenClaimValueMismatch": "Claim value is not allowed. Access denied.",
    "JwtInvalid": "JWT validation failed",
}


def _jwk_to_key(jwk: dict[str, Any]) -> Any:
    """Turn a JWKS member into the matching PyJWT key type."""
    try:
        key_type = jwk.get("kty")
        if key_type == "RSA":
            return RSAAlgorithm.from_jwk(json.dumps(jwk))
        if key_type == "EC":
            return ECAlgorithm.from_jwk(json.dumps(jwk))
        if key_type == "oct":
            return HMACAlgorithm.from_jwk(json.dumps(jwk))
    except (InvalidTokenError, ValueError) as exc:
        raise _JwtValidationError("JwtInvalid", "Invalid signing key") from exc
    raise _JwtValidationError("JwtInvalid", "Unsupported signing key type")


def _decode_signed_token(
    token: str,
    key: Any,
    algorithm: str,
    *,
    require_expiration: bool,
    leeway: int,
) -> dict[str, Any]:
    try:
        return jwt.decode(
            token,
            key,
            algorithms=[algorithm],
            options={
                "verify_aud": False,
                "verify_iss": False,
                "require": ["exp"] if require_expiration else [],
            },
            leeway=leeway,
        )
    except ExpiredSignatureError as exc:
        raise _expired_token_error(token) from exc
    except ImmatureSignatureError as exc:
        raise _JwtValidationError("JwtInvalid", "Token is not yet valid") from exc
    except InvalidSignatureError as exc:
        raise _JwtValidationError("TokenSignatureInvalid", "Signature validation failed") from exc
    except InvalidTokenError as exc:
        raise _token_error(exc) from exc


def _decode_unsigned_token(token: str, *, require_expiration: bool, leeway: int) -> dict[str, Any]:
    try:
        return jwt.decode(
            token,
            options={
                "verify_signature": False,
                "verify_aud": False,
                "verify_iss": False,
                "verify_exp": True,
                "verify_nbf": True,
                "require": ["exp"] if require_expiration else [],
            },
            algorithms=["none"],
            leeway=leeway,
        )
    except ExpiredSignatureError as exc:
        raise _expired_token_error(token) from exc
    except ImmatureSignatureError as exc:
        raise _JwtValidationError("JwtInvalid", "Token is not yet valid") from exc
    except InvalidTokenError as exc:
        raise _token_error(exc) from exc


@dataclass(frozen=True)
class ValidateJwt(PolicyNode):
    header_name: str | None
    query_parameter_name: str | None
    token_value: str | None
    failed_validation_httpcode: str | int = "401"
    failed_validation_error_message: str | None = None
    require_scheme: str | None = None
    require_expiration_time: str | bool = True
    require_signed_tokens: str | bool = True
    clock_skew: str | int = 0
    output_token_variable_name: str | None = None
    openid_config_urls: list[str] = field(default_factory=list)
    issuer_signing_keys: list[IssuerSigningKey] = field(default_factory=list)
    issuers: list[str] = field(default_factory=list)
    audiences: list[str] = field(default_factory=list)
    required_claims: list[RequiredClaim] = field(default_factory=list)

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        raise RuntimeError("validate-jwt must be executed through apply_async")

    def _extract_token(self, req: PolicyRequest, runtime: PolicyRuntime | None) -> str | None:
        """Find the bearer token, wherever the policy says it lives.

        A named header wins, then a named query parameter, then an explicit
        token expression. When a scheme is required on Authorization, a value
        without that exact prefix counts as no token at all.
        """
        header_name = render_policy_value(self.header_name or "", req, runtime) if self.header_name else None
        if header_name:
            header_value = req.headers.get(header_name.lower())
            if header_value is None:
                return None
            if self.require_scheme and header_name.lower() == "authorization":
                expected_prefix = f"{render_policy_value(self.require_scheme, req, runtime)} "
                if not header_value.startswith(expected_prefix):
                    return None
                return header_value[len(expected_prefix) :].strip()
            return header_value.strip()

        query_name = (
            render_policy_value(self.query_parameter_name or "", req, runtime) if self.query_parameter_name else None
        )
        if query_name:
            return req.query.get(query_name)

        return render_policy_value(self.token_value or "", req, runtime) if self.token_value else None

    def _publish_claims(
        self, req: PolicyRequest, runtime: PolicyRuntime | None, *, claims: dict[str, Any], token: str
    ) -> None:
        """Expose the validated claims to later policy and to route authorization."""
        req.variables["_last_jwt_claims"] = claims
        _record_variable_write(runtime, "_last_jwt_claims", claims, "validate-jwt")
        if self.output_token_variable_name:
            jwt_value = JwtValue(claims, token)
            req.variables[self.output_token_variable_name] = jwt_value
            _record_variable_write(runtime, self.output_token_variable_name, jwt_value, "validate-jwt")
        _record_jwt_validation(
            runtime,
            {
                "status": "valid",
                "issuer": claims.get("iss"),
                "audience": claims.get("aud"),
                "output_variable": self.output_token_variable_name,
            },
        )

    async def apply_async(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        """Validate a JWT and publish its claims, or refuse the call."""
        token = self._extract_token(req, runtime)
        if not token:
            return self._failure(req, runtime, "TokenNotPresent", "JWT not present.")

        if runtime is None or runtime.http_client is None:
            raise HTTPException(status_code=500, detail="validate-jwt requires an HTTP client")

        try:
            claims = await self._decode_token(token, req, runtime)
            self._validate_claims(claims, req, runtime)
        except _JwtValidationError as exc:
            _record_jwt_validation(runtime, {"status": "invalid", "detail": exc.detail, "reason": exc.reason})
            return self._failure(req, runtime, exc.reason, exc.detail, exc.public)
        except HTTPException as exc:
            _record_jwt_validation(runtime, {"status": "invalid", "detail": exc.detail})
            req.variables["_policy_error_detail"] = str(exc.detail)
            return ResponseSpec(
                status_code=_policy_int(self.failed_validation_httpcode, req, runtime, default=401),
                headers={"content-type": "text/plain"},
                body=self._failure_message(req, runtime, "JwtInvalid", str(exc.detail)).encode("utf-8"),
            )

        self._publish_claims(req, runtime, claims=claims, token=token)
        return None

    def _failure(
        self, req: PolicyRequest, runtime: PolicyRuntime | None, reason: str, detail: str, public: str | None = None
    ) -> ResponseSpec:
        _record_jwt_validation(runtime, {"status": "invalid", "detail": detail, "reason": reason})
        req.variables["_policy_error_detail"] = detail
        req.variables["_policy_error_reason"] = reason
        # A live gateway wraps the message in its error envelope (observed 2026-12-04).
        return _json_error_response(
            _policy_int(self.failed_validation_httpcode, req, runtime, default=401),
            self._failure_message(req, runtime, reason, public or detail),
        )

    def _failure_message(self, req: PolicyRequest, runtime: PolicyRuntime | None, reason: str, detail: str) -> str:
        if self.failed_validation_error_message is not None:
            return render_policy_value(self.failed_validation_error_message, req, runtime)
        if reason in {
            "TokenClaimNotFound",
            "TokenClaimValueMismatch",
            "JwtInvalid",
            "Invalid JWT.",
            "TokenNoExpiration",
        }:
            return detail
        return _DEFAULT_JWT_FAILURE_MESSAGES.get(reason, detail)

    def _decode_settings(self, req: PolicyRequest, runtime: PolicyRuntime) -> tuple[bool, int, bool]:
        require_signed = _policy_bool(self.require_signed_tokens, req, runtime, default=True)
        clock_skew = _nonnegative_policy_int(
            str(self.clock_skew), req, runtime, name="validate-jwt clock-skew", default=0
        )
        require_expiration = _policy_bool(self.require_expiration_time, req, runtime, default=True)
        return require_signed, clock_skew, require_expiration

    def _openid_config_urls(self, req: PolicyRequest, runtime: PolicyRuntime) -> list[str]:
        return [render_policy_value(url, req, runtime) for url in self.openid_config_urls]

    async def _candidate_signing_keys(
        self,
        kid: str | None,
        req: PolicyRequest,
        runtime: PolicyRuntime,
    ) -> list[tuple[Any, dict[str, Any] | None]]:
        if self.issuer_signing_keys:
            matching = [item for item in self.issuer_signing_keys if item.key_id == kid]
            keys = matching or self.issuer_signing_keys
            return [(item.key, None) for item in keys]

        urls = self._openid_config_urls(req, runtime)
        if not urls:
            raise HTTPException(status_code=500, detail="validate-jwt requires at least one openid-config url")
        candidates: list[tuple[Any, dict[str, Any] | None]] = []
        for url in urls:
            metadata, jwks = await _load_openid_configuration(url, runtime)
            keys = [item for item in jwks.get("keys") or [] if isinstance(item, dict)]
            if kid:
                keys = [item for item in keys if item.get("kid") == kid] or keys
            candidates.extend((_jwk_to_key(item), metadata) for item in keys)
        return candidates

    @staticmethod
    def _decode_candidates(
        token: str,
        algorithm: str,
        candidates: list[tuple[Any, dict[str, Any] | None]],
        *,
        require_expiration: bool,
        leeway: int,
        has_explicit_issuers: bool,
        kid: str | None = None,
    ) -> dict[str, Any]:
        if not candidates:
            raise _JwtValidationError("TokenSignatureKeyNotFound", "No signing key matched the token")
        last_error: _JwtValidationError | None = None
        for key, metadata in candidates:
            try:
                claims = _decode_signed_token(
                    token, key, algorithm, require_expiration=require_expiration, leeway=leeway
                )
                if not has_explicit_issuers and metadata and metadata.get("issuer"):
                    claims["_metadata_issuer"] = metadata.get("issuer")
                return claims
            except _JwtValidationError as exc:
                last_error = exc
        if last_error is not None and last_error.reason == "TokenSignatureInvalid" and not kid:
            raise _key_not_found_error([key for key, _metadata in candidates])
        raise last_error or _JwtValidationError("JwtInvalid", "JWT validation failed")

    async def _decode_token(
        self,
        token: str,
        req: PolicyRequest,
        runtime: PolicyRuntime,
    ) -> dict[str, Any]:
        try:
            unverified = jwt.get_unverified_header(token)
        except InvalidTokenError as exc:
            detail = "IDX12741: JWT must have three segments (JWS) or five segments (JWE)."
            raise _JwtValidationError("Invalid JWT.", detail, str(exc)) from exc

        algorithm = unverified.get("alg")
        require_signed, clock_skew, require_expiration = self._decode_settings(req, runtime)
        if algorithm == "none":
            if require_signed:
                raise _JwtValidationError("TokenSignatureInvalid", "Unsigned tokens are not allowed")
            return _decode_unsigned_token(token, require_expiration=require_expiration, leeway=clock_skew)
        if algorithm not in _SUPPORTED_JWT_ALGORITHMS:
            raise _JwtValidationError("TokenSignatureInvalid", f"Unsupported JWT algorithm: {algorithm}")
        candidates = await self._candidate_signing_keys(unverified.get("kid"), req, runtime)
        return self._decode_candidates(
            token,
            algorithm,
            candidates,
            require_expiration=require_expiration,
            leeway=clock_skew,
            has_explicit_issuers=bool(self.issuers),
            kid=unverified.get("kid"),
        )

    def _check_issuer(self, claims: dict[str, Any], req: PolicyRequest, runtime: PolicyRuntime | None) -> None:
        """The issuer must be one the policy names, or the one discovered from metadata."""
        expected = [render_policy_value(item, req, runtime) for item in self.issuers]
        if not expected and claims.get("_metadata_issuer"):
            expected = [str(claims.get("_metadata_issuer"))]
        if expected and str(claims.get("iss") or "") not in expected:
            raise _invalid_issuer_error(claims, expected)

    def _check_audience(self, claims: dict[str, Any], req: PolicyRequest, runtime: PolicyRuntime | None) -> None:
        """`aud` may be a single value or a list; one overlap is enough."""
        expected = [render_policy_value(item, req, runtime) for item in self.audiences]
        if not expected:
            return
        actual_aud = claims.get("aud")
        if isinstance(actual_aud, list):
            audiences = [str(item) for item in actual_aud]
        else:
            audiences = [str(actual_aud)] if actual_aud else []
        if not set(expected).intersection(audiences):
            detail = (
                f"IDX10214: Audience validation failed. Audiences: '{', '.join(audiences)}'. Did not match: "
                f"validationParameters.ValidAudience: 'null' or validationParameters.ValidAudiences: '{', '.join(expected)}'."
            )
            raise _JwtValidationError("TokenInvalidAudience", detail, "Invalid audience")

    @staticmethod
    def _claim_values(actual: Any, separator: str | None) -> list[str]:
        """A claim's values, whether it is a list, a delimited string, or a scalar."""
        if isinstance(actual, list):
            return [str(item) for item in actual]
        if separator and isinstance(actual, str):
            return [item.strip() for item in actual.split(separator) if item.strip()]
        return [str(actual)]

    def _check_required_claims(self, claims: dict[str, Any], req: PolicyRequest, runtime: PolicyRuntime | None) -> None:
        """Each required claim must be present and match, by `any` or by `all`."""
        for claim in self.required_claims:
            actual = claims.get(claim.name)
            if actual is None:
                raise _JwtValidationError(
                    "TokenClaimNotFound", f"JWT is missing the following claims: {claim.name}. Access denied."
                )

            actual_values = set(self._claim_values(actual, claim.separator))
            expected = {render_policy_value(item, req, runtime) for item in claim.values}
            satisfied = (
                bool(expected.intersection(actual_values)) if claim.match == "any" else expected.issubset(actual_values)
            )
            if not satisfied:
                actual_text = ", ".join(sorted(actual_values))
                wanted = ",".join(render_policy_value(item, req, runtime) for item in claim.values)
                raise _JwtValidationError(
                    "TokenClaimValueMismatch",
                    f"Claim value mismatch: {claim.name}={wanted}.",
                    f"Claim {claim.name} value of {actual_text} is not allowed. Access denied.",
                )

    def _validate_claims(self, claims: dict[str, Any], req: PolicyRequest, runtime: PolicyRuntime | None) -> None:
        self._check_issuer(claims, req, runtime)
        self._check_audience(claims, req, runtime)
        self._check_required_claims(claims, req, runtime)


def _invalid_issuer_error(claims: dict[str, Any], expected: list[str]) -> _JwtValidationError:
    detail = (
        f"IDX10205: Issuer validation failed. Issuer: '{claims.get('iss') or ''}'. Did not match: "
        f"validationParameters.ValidIssuer: '' or validationParameters.ValidIssuers: '{', '.join(expected)}'."
    )
    return _JwtValidationError("TokenInvalidIssuer", detail, "Invalid issuer")


ENTRA_AUTHORITY = "https://login.microsoftonline.com"


@dataclass(frozen=True)
class ValidateAzureAdToken(ValidateJwt):
    """validate-azure-ad-token: validate-jwt with Microsoft Entra discovery for one tenant.

    Keys come from {entra_authority}/{tenant-id}/v2.0. With the default Entra
    authority, v1 (sts.windows.net) and v2 issuers for the tenant are accepted;
    with a local authority the discovered issuer is the only one accepted.
    """

    tenant_id: str = ""
    client_application_ids: list[str] = field(default_factory=list)

    def _authority(self, runtime: PolicyRuntime | None) -> str:
        configured = runtime.gateway_config.entra_authority if runtime and runtime.gateway_config else ""
        return (configured or ENTRA_AUTHORITY).rstrip("/")

    def _tenant(self, req: PolicyRequest, runtime: PolicyRuntime | None) -> str:
        tenant = render_policy_value(self.tenant_id, req, runtime).strip()
        if not tenant:
            raise HTTPException(status_code=500, detail="validate-azure-ad-token requires tenant-id")
        return tenant

    def _failure(
        self, req: PolicyRequest, runtime: PolicyRuntime | None, reason: str, detail: str, public: str | None = None
    ) -> ResponseSpec:
        if reason == "TokenNotPresent":
            detail = "Azure AD JWT not present"
        return super()._failure(req, runtime, reason, detail, public)

    def _failure_message(self, req: PolicyRequest, runtime: PolicyRuntime | None, reason: str, detail: str) -> str:
        # A live gateway names Azure AD and, unlike validate-jwt, ends without a full stop (observed 2026-12-04).
        if reason == "TokenNotPresent" and self.failed_validation_error_message is None:
            return "Azure AD JWT not present"
        return super()._failure_message(req, runtime, reason, detail)

    def _openid_config_urls(self, req: PolicyRequest, runtime: PolicyRuntime) -> list[str]:
        return [f"{self._authority(runtime)}/{self._tenant(req, runtime)}/v2.0/.well-known/openid-configuration"]

    def _check_issuer(self, claims: dict[str, Any], req: PolicyRequest, runtime: PolicyRuntime | None) -> None:
        expected = {str(claims.get("_metadata_issuer") or "")} - {""}
        if self._authority(runtime) == ENTRA_AUTHORITY:
            tenant = self._tenant(req, runtime)
            expected |= {f"https://sts.windows.net/{tenant}/", f"{ENTRA_AUTHORITY}/{tenant}/v2.0"}
        if str(claims.get("iss") or "") not in expected:
            raise _invalid_issuer_error(claims, sorted(expected))

    def _validate_claims(self, claims: dict[str, Any], req: PolicyRequest, runtime: PolicyRuntime | None) -> None:
        super()._validate_claims(claims, req, runtime)
        if not self.client_application_ids:
            return
        allowed = {render_policy_value(item, req, runtime) for item in self.client_application_ids}
        # v2 tokens name the calling application in azp, v1 tokens in appid.
        caller = str(claims.get("azp") or claims.get("appid") or "")
        if caller not in allowed:
            raise _JwtValidationError(
                "TokenClaimValueMismatch", f"Client application {caller or '(none)'} is not allowed. Access denied."
            )


def _decode_policy_key(value: str) -> bytes:
    try:
        return base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise HTTPException(status_code=500, detail="validate-jwt issuer-signing-keys key must be Base64") from exc


def _parse_issuer_signing_keys(el: Element) -> list[IssuerSigningKey]:
    keys: list[IssuerSigningKey] = []
    for key_el in el.findall("key"):
        if key_el.attrib.get("certificate-id"):
            raise HTTPException(status_code=500, detail="validate-jwt certificate-id signing keys are unsupported")
        modulus = key_el.attrib.get("n")
        exponent = key_el.attrib.get("e")
        if (modulus is None) != (exponent is None):
            raise HTTPException(status_code=500, detail="validate-jwt signing key requires both n and e")
        if modulus is not None:
            key: Any = RSAAlgorithm.from_jwk(json.dumps({"kty": "RSA", "n": modulus, "e": exponent}))
        else:
            key = _decode_policy_key(_text_or_empty(key_el))
        keys.append(IssuerSigningKey(key_id=key_el.attrib.get("id"), key=key))
    if not keys:
        raise HTTPException(status_code=500, detail="validate-jwt issuer-signing-keys requires a key")
    return keys


def _parse_required_claims(el: Element, policy_name: str) -> list[RequiredClaim]:
    required_claims: list[RequiredClaim] = []
    required_claims_el = el.find("required-claims")
    if required_claims_el is not None:
        for claim_el in required_claims_el.findall("claim"):
            name = (claim_el.attrib.get("name") or "").strip()
            if not name:
                raise HTTPException(status_code=500, detail=f"{policy_name} claim missing name")
            values = [_text_or_empty(value_el) for value_el in claim_el.findall("value") if _text_or_empty(value_el)]
            match = str(claim_el.attrib.get("match") or "all")
            if match not in {"all", "any"}:
                raise HTTPException(status_code=500, detail=f"{policy_name} claim match must be all or any")
            required_claims.append(
                RequiredClaim(
                    name=name,
                    values=values,
                    match=match,
                    separator=str(claim_el.attrib.get("separator")) if claim_el.attrib.get("separator") else None,
                )
            )
    return required_claims


def _parse_validate_jwt(el: Element) -> ValidateJwt:
    source_attributes = ("header-name", "query-parameter-name", "token-value")
    source_count = sum(el.attrib.get(name) is not None for name in source_attributes)
    if source_count != 1:
        raise HTTPException(status_code=500, detail="validate-jwt requires exactly one token source")

    required_claims = _parse_required_claims(el, "validate-jwt")

    audiences_el = el.find("audiences")
    audiences = [_text_or_empty(item) for item in el.findall("./audiences/audience") if _text_or_empty(item)]
    if audiences_el is not None and not audiences:
        raise HTTPException(status_code=500, detail="validate-jwt audiences requires at least one audience")

    decryption_keys_el = el.find("decryption-keys")
    if decryption_keys_el is not None:
        # The public policy supports JWE decryption, but the simulator has no
        # certificate/private-key store. Reject it instead of silently ignoring
        # the configured keys. See the validate-jwt policy reference.
        raise HTTPException(status_code=500, detail="validate-jwt decryption-keys are unsupported")

    signing_keys_el = el.find("issuer-signing-keys")
    return ValidateJwt(
        header_name=el.attrib.get("header-name"),
        query_parameter_name=el.attrib.get("query-parameter-name"),
        token_value=el.attrib.get("token-value"),
        failed_validation_httpcode=el.attrib.get("failed-validation-httpcode") or "401",
        failed_validation_error_message=el.attrib.get("failed-validation-error-message"),
        require_scheme=el.attrib.get("require-scheme"),
        require_expiration_time=el.attrib.get("require-expiration-time") or "true",
        require_signed_tokens=el.attrib.get("require-signed-tokens") or "true",
        clock_skew=el.attrib.get("clock-skew") or "0",
        output_token_variable_name=el.attrib.get("output-token-variable-name"),
        openid_config_urls=[
            str(item.attrib.get("url")) for item in el.findall("openid-config") if item.attrib.get("url")
        ],
        issuers=[_text_or_empty(item) for item in el.findall("./issuers/issuer") if _text_or_empty(item)],
        audiences=audiences,
        issuer_signing_keys=_parse_issuer_signing_keys(signing_keys_el) if signing_keys_el is not None else [],
        required_claims=required_claims,
    )


def _application_ids(el: Element, container: str) -> list[str]:
    return [_text_or_empty(item) for item in el.findall(f"./{container}/application-id") if _text_or_empty(item)]


def _parse_validate_azure_ad_token(el: Element) -> ValidateAzureAdToken:
    """Microsoft documents the element at
    https://learn.microsoft.com/en-us/azure/api-management/validate-azure-ad-token-policy
    """
    tenant_id = (el.attrib.get("tenant-id") or "").strip()
    if not tenant_id:
        raise HTTPException(status_code=500, detail="validate-azure-ad-token requires tenant-id")
    explicit_sources = [name for name in ("header-name", "query-parameter-name", "token-value") if el.attrib.get(name)]
    if len(explicit_sources) > 1:
        raise HTTPException(status_code=500, detail="validate-azure-ad-token allows only one token source")
    if el.find("decryption-keys") is not None:
        raise HTTPException(status_code=500, detail="validate-azure-ad-token decryption-keys are unsupported")
    header_name = el.attrib.get("header-name") or (None if explicit_sources else "Authorization")
    audiences = [_text_or_empty(item) for item in el.findall("./audiences/audience") if _text_or_empty(item)]
    # A backend application ID is the token audience, as a bare GUID or an api:// URI.
    for application_id in _application_ids(el, "backend-application-ids"):
        audiences.extend([application_id, f"api://{application_id}"])
    return ValidateAzureAdToken(
        header_name=header_name,
        query_parameter_name=el.attrib.get("query-parameter-name"),
        token_value=el.attrib.get("token-value"),
        failed_validation_httpcode=el.attrib.get("failed-validation-httpcode") or "401",
        failed_validation_error_message=el.attrib.get("failed-validation-error-message"),
        require_scheme="Bearer" if (header_name or "").lower() == "authorization" else None,
        output_token_variable_name=el.attrib.get("output-token-variable-name"),
        audiences=audiences,
        required_claims=_parse_required_claims(el, "validate-azure-ad-token"),
        tenant_id=tenant_id,
        client_application_ids=_application_ids(el, "client-application-ids"),
    )


async def _load_openid_configuration(url: str, runtime: PolicyRuntime) -> tuple[dict[str, Any], dict[str, Any]]:
    now = runtime.clock() if runtime.clock is not None else time.monotonic()
    cached = runtime.openid_cache.get(url)
    if cached is not None:
        cached_at, metadata, jwks = cached
        if now - cached_at < 3600:
            return metadata, jwks
        runtime.openid_cache.pop(url, None)
    if runtime.http_client is None:
        raise HTTPException(status_code=500, detail="validate-jwt requires an HTTP client")
    metadata_response = await runtime.http_client.get(url, timeout=runtime.timeout_seconds)
    metadata_response.raise_for_status()
    metadata = metadata_response.json()
    if not isinstance(metadata, dict) or not metadata.get("jwks_uri"):
        raise HTTPException(status_code=500, detail="Invalid openid-config document")
    jwks_response = await runtime.http_client.get(str(metadata["jwks_uri"]), timeout=runtime.timeout_seconds)
    jwks_response.raise_for_status()
    jwks = jwks_response.json()
    if not isinstance(jwks, dict):
        raise HTTPException(status_code=500, detail="Invalid JWKS document")
    runtime.openid_cache[url] = (now, metadata, jwks)
    return metadata, jwks
