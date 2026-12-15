"""APIM error handling: what counts as a policy error and what LastError says.

Spec: https://learn.microsoft.com/en-us/azure/api-management/api-management-error-handling-policies

Processing "immediately jumps to the on-error policy section" when an error
occurs. The predefined-errors table lists deliberate policy refusals as
errors, and the validation policy logs state that a prevent error is
propagated to context.LastError, so responses produced by those policies enter
on-error just like an exception. return-response and mock-response are not
errors.

Policy nodes carry the optional ``id`` attribute and parser-built nested path
so ``Path`` and ``PolicyId`` can be exposed through on-error.
"""

from __future__ import annotations

import json
import re
import ssl
from typing import Any

import httpx
from fastapi import HTTPException

from app.policy_catalogue import CATALOGUE

# Policies whose deliberate refusal responses the docs list as predefined errors.
ERROR_RESPONSE_POLICIES = frozenset(element.name for element in CATALOGUE if element.refusal_is_error)

# context.LastError as a mapping; a live gateway leaves some properties null.
LastError = dict[str, str | None]

_KEBAB = re.compile(r"(?<!^)(?=[A-Z])")


def element_name(step: Any) -> str:
    """The policy element name for a parsed node, e.g. CheckHeader -> check-header."""
    return _KEBAB.sub("-", type(step).__name__).lower()


def build_last_error(
    *,
    source: str,
    reason: str | None = "",
    message: str = "",
    scope: str | None = "",
    section: str = "",
    path: str | None = "",
    policy_id: str | None = "",
) -> LastError:
    """The one place a context.LastError dict is built.

    As a live gateway reports them (tests/fixtures/azure_capture/traces.jsonl):
    Scope is the kind of scope alone, `operation` not `operation:<id>`, and
    Path is null for a policy that is not nested in another.
    """
    return {
        "Source": source,
        "Reason": reason,
        "Message": message,
        "Scope": scope.split(":", 1)[0] if scope else scope,
        "Section": section,
        "Path": path or None,
        "PolicyId": policy_id,
    }


# (substring of the message, reason) in match order, per the predefined tables.
_REASONS_BY_SOURCE: dict[str, list[tuple[str, str]]] = {
    "rate-limit": [("", "RateLimitExceeded")],
    "rate-limit-by-key": [("", "RateLimitExceeded")],
    "quota": [("", "QuotaExceeded")],
    "limit-concurrency": [("", "ConcurrencyLimitTimedOut")],
    "quota-by-key": [("", "QuotaExceeded")],
    "ip-filter": [("parse", "FailedToParseCallerIP"), ("block", "CallerIpBlocked"), ("", "CallerIpNotAllowed")],
    "check-header": [("not found", "HeaderNotFound"), ("", "HeaderValueNotAllowed")],
    "validate-jwt": [
        ("not present", "TokenNotPresent"),
        ("signature", "TokenSignatureInvalid"),
        ("audience", "TokenInvalidAudience"),
        ("issuer", "TokenInvalidIssuer"),
        ("expired", "TokenExpired"),
        ("missing required claim", "TokenClaimNotFound"),
        ("claim", "TokenClaimValueMismatch"),
        ("", "JwtInvalid"),
    ],
}


def _reason_for(source: str, message: str) -> str:
    lowered = message.lower()
    for needle, reason in _REASONS_BY_SOURCE.get(source, []):
        if needle in lowered:
            return reason
    return ""


def _refusal_message(body: bytes) -> str:
    """The message a refusal carried: the envelope's message field, else the raw text."""
    text = body.decode("utf-8", errors="replace")
    try:
        parsed = json.loads(text)
    except ValueError:
        return text
    if isinstance(parsed, dict) and isinstance(parsed.get("message"), str):
        return parsed["message"]
    return text


_NAME_NOT_RESOLVED = (
    "name or service not known",
    "nodename nor servname",
    "name resolution",
    "getaddrinfo",
    "no address",
)


class ForwardBodyError(Exception):
    """The request body could not be produced for the backend, such as json-to-xml given invalid JSON."""


def _certificate_rejected(exc: BaseException | None) -> bool:
    """True when certificate validation failed anywhere in the exception's cause chain."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, ssl.SSLCertVerificationError):
            return True
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return False


def _connection_failure(exc: Exception | None) -> tuple[str | None, str]:
    """Reason and Message a live gateway gave for a request it could not send."""
    if isinstance(exc, ForwardBodyError):
        return None, str(exc)
    if isinstance(exc, httpx.TimeoutException):
        return "Timeout", "Request to the backend service timed out"
    if isinstance(exc, (httpx.RemoteProtocolError, httpx.ReadError)):
        # The backend closed the connection without answering.
        return "BackendConnectionFailure", "Underlying transport connection was unexpectedly closed."
    if _certificate_rejected(exc):
        # As a live gateway reported a backend certificate it would not accept (2026-12-11).
        return (
            "BackendConnectionFailure",
            "The remote certificate was rejected by the provided RemoteCertificateValidationCallback.",
        )
    text = str(exc).lower()
    if any(marker in text for marker in _NAME_NOT_RESOLVED):
        return "BackendConnectionFailure", "No such host is known."
    request = getattr(exc, "_request", None)
    if request is None:
        return "BackendConnectionFailure", str(exc) or "Backend connection failure"
    port = request.url.port or (443 if request.url.scheme == "https" else 80)
    return "BackendConnectionFailure", f"LogError connecting to {request.url.host}:{port}"


class CircuitOpenError(Exception):
    """No backend may be called: a circuit breaker is open, or every member of a pool has one open.

    Reason and Message are as a live gateway gave them (2026-12-08).
    """

    def __init__(self, reason: str, message: str, *, retry_after: str | None):
        super().__init__(message)
        self.reason = reason
        self.retry_after = retry_after


def connection_last_error(exc: Exception | None, *, policy: str, section: str) -> LastError:
    """LastError for a request the gateway could not send, to a backend or from send-request.

    A live gateway names the request forwarder as the source whichever policy
    sent the request, repeats the policy's name as the path, and gives no scope
    or policy ID (tests/fixtures/azure_capture/traces.jsonl).
    """
    if isinstance(exc, CircuitOpenError):
        return build_last_error(
            source=policy, reason=exc.reason, message=str(exc), scope=None, section=section, policy_id=None
        )
    reason, message = _connection_failure(exc)
    return build_last_error(
        source="request-forwarder",
        reason=reason,
        message=message,
        scope=None,
        section=section,
        path=f"{policy}\\{policy}",
        policy_id=None,
    )


class GatewayFailure(HTTPException):
    """A policy failure a live gateway reports with a Reason of its own, GatewayFailure unless given."""

    def __init__(self, message: str, *, reason: str = "GatewayFailure") -> None:
        super().__init__(status_code=500, detail=message)
        self.reason = reason


class PolicyConnectionError(HTTPException):
    """A policy could not send its request; carries the LastError to report."""

    def __init__(self, exc: Exception, *, policy: str):
        super().__init__(status_code=500, detail=f"{policy} failed: {exc}")
        self.cause = exc
        self.policy = policy


def response_last_error(
    source: str,
    body: bytes,
    *,
    scope: str,
    section: str,
    path: str = "",
    policy_id: str = "",
    reason: str | None = None,
    details: str | None = None,
) -> LastError | None:
    """LastError for a refusal response, or None when the response is not an error.

    A policy that knows its predefined Reason records it; otherwise the Reason is
    inferred from the message text. Validation policies pass their private
    details separately because APIM deliberately returns a generic public
    response for outbound validation failures.
    """
    if source not in ERROR_RESPONSE_POLICIES:
        return None
    message = details if details is not None else _refusal_message(body)
    return build_last_error(
        source=source,
        reason=reason or _reason_for(source, message),
        message=message,
        scope=scope,
        section=section,
        path=path,
        policy_id=policy_id,
    )


_INT_PARSE = re.compile(r"invalid literal for int\(\) with base 10: '(.*)'$", re.S)


def _dotnet_message(exc: Exception) -> str:
    """What .NET says for the failures an expression most often hits, as a live gateway reports them."""
    if isinstance(exc, KeyError):
        dictionary = getattr(exc, "dictionary", "")
        return (
            f"The given key '{exc.args[0]}' was not present in the {dictionary + ' ' if dictionary else ''}dictionary."
        )
    text = str(exc)
    if isinstance(exc, (TypeError, AttributeError)) and "NoneType" in text:
        return "Object reference not set to an instance of an object."
    parsed = _INT_PARSE.match(text)
    if parsed:
        return f"The input string '{parsed.group(1)}' was not in a correct format."
    return text


def _expression_failure(exc: Exception) -> str:
    said = _dotnet_message(exc)
    prefix = "Expression evaluation failed."
    return said if said.startswith(prefix) else f"{prefix} {said}"


def exception_last_error(
    exc: Exception,
    source: str,
    *,
    scope: str,
    section: str,
    path: str = "",
    policy_id: str = "",
) -> tuple[int, LastError]:
    """Status code and LastError for an exception raised while a policy ran.

    HTTPException carries its own status (a misconfigured policy is a 500). Any
    other exception is a runtime failure while evaluating an expression, which
    the docs name ExpressionValueEvaluationFailure. A timeout is Timeout. The
    docs list no other predefined reason, so the rest are left empty.
    """
    if isinstance(exc, PolicyConnectionError):
        return 500, connection_last_error(exc.cause, policy=exc.policy, section=section)
    if isinstance(exc, GatewayFailure):
        return 500, build_last_error(
            source=source,
            reason=exc.reason,
            message=str(exc.detail),
            scope=scope,
            section=section,
            path=path,
            policy_id=policy_id,
        )
    if isinstance(exc, HTTPException):
        timed_out = isinstance(exc.__cause__, httpx.TimeoutException)
        return exc.status_code, build_last_error(
            source=source,
            # A live gateway leaves Reason null for a policy that fails outright.
            reason="Timeout" if timed_out else None if exc.status_code == 500 else "",
            message=str(exc.detail),
            scope=scope,
            section=section,
            path=path,
            policy_id=policy_id,
        )
    return 500, build_last_error(
        source=source,
        reason="ExpressionValueEvaluationFailure",
        message=_expression_failure(exc),
        scope=scope,
        section=section,
        path=path,
        policy_id=policy_id,
    )
