"""The policies that decide whether a caller may proceed: check-header, ip-filter and cors, with their parsers."""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from urllib.parse import urlsplit
from xml.etree.ElementTree import Element

from fastapi import HTTPException

from app.apim_expr import is_apim_expression
from app.policy_model import PolicyNode, PolicyRequest, PolicyRuntime, ResponseSpec
from app.policy_values import (
    _header_ci,
    _json_error_response,
    _policy_bool,
    _policy_int,
    _queue_response_header,
    _record_step,
    _reject_unknown_attributes,
    _required_attr,
    _text_or_empty,
    render_policy_value,
)


@dataclass(frozen=True)
class CheckHeader(PolicyNode):
    """Require a request header, optionally with one of a set of values.

    https://learn.microsoft.com/en-us/azure/api-management/check-header-policy
    name, failed-check-httpcode, failed-check-error-message and ignore-case are
    all required and may be policy expressions. The docs do not say how a header
    sent several times is compared; the value is compared as the gateway
    received it (repeated headers already joined by the HTTP layer).
    The docs also do not show the error body; the caller gets the configured
    message in the JSON envelope the other policies use.
    """

    name: str
    status_code: str
    message: str
    ignore_case: str
    values: tuple[str, ...]

    def _resolve_status(self, req: PolicyRequest, runtime: PolicyRuntime | None) -> int:
        raw = str(render_policy_value(self.status_code, req, runtime)).strip()
        try:
            return int(raw)
        except ValueError as exc:
            raise HTTPException(
                status_code=500, detail="check-header failed-check-httpcode must be an integer"
            ) from exc

    def _resolve_ignore_case(self, req: PolicyRequest, runtime: PolicyRuntime | None) -> bool:
        raw = str(render_policy_value(self.ignore_case, req, runtime)).strip().lower()
        if raw not in {"true", "false"}:
            raise HTTPException(status_code=500, detail="check-header ignore-case must be true or false")
        return raw == "true"

    def _value_allowed(self, actual: str, ignore_case: bool) -> bool:
        if not self.values:
            return True
        if ignore_case:
            return actual.lower() in {value.lower() for value in self.values}
        return actual in self.values

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        name = render_policy_value(self.name, req, runtime).strip().lower()
        actual = req.headers.get(name)
        if actual is not None and self._value_allowed(actual, self._resolve_ignore_case(req, runtime)):
            return None
        req.variables["_policy_error_reason"] = "HeaderNotFound" if actual is None else "HeaderValueNotAllowed"
        written = render_policy_value(self.name, req, runtime).strip()
        problem = "was not found in the request" if actual is None else "does not contain required value"
        req.variables["_policy_error_detail"] = f"Header {written} {problem}. Access denied."
        return _json_error_response(self._resolve_status(req, runtime), render_policy_value(self.message, req, runtime))


IpAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


def _unmapped(ip: IpAddress) -> IpAddress:
    """An IPv4-mapped IPv6 address as the IPv4 one it carries: a dual-stack socket reports IPv4 peers so."""
    mapped = ip.ipv4_mapped if isinstance(ip, ipaddress.IPv6Address) else None
    return ip if mapped is None else mapped


@dataclass(frozen=True)
class IpFilter(PolicyNode):
    """Allow or forbid calls by caller address.

    https://learn.microsoft.com/en-us/azure/api-management/ip-filter-policy
    Error messages are the predefined ones in
    https://learn.microsoft.com/en-us/azure/api-management/api-management-error-handling-policies
    The docs do not state the status code or body the caller sees; 403 with the
    JSON error envelope is used, carrying the predefined message.
    """

    action: str
    ranges: tuple[tuple[IpAddress, IpAddress], ...]

    def _matches(self, ip: IpAddress) -> bool:
        ip = _unmapped(ip)
        ends = ((_unmapped(low), _unmapped(high)) for low, high in self.ranges)
        return any(low.version == ip.version == high.version and low <= ip <= high for low, high in ends)

    def _resolve_action(self, req: PolicyRequest, runtime: PolicyRuntime | None) -> str:
        action = render_policy_value(self.action, req, runtime).strip().lower()
        if action not in {"allow", "forbid"}:
            raise HTTPException(status_code=500, detail="ip-filter action must be allow or forbid")
        return action

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        action = self._resolve_action(req, runtime)
        ip_raw = req.variables.get("client_ip")
        try:
            ip = ipaddress.ip_address(ip_raw.strip()) if isinstance(ip_raw, str) else None
        except ValueError:
            ip = None
        if ip is None:
            req.variables["_policy_error_reason"] = "FailedToParseCallerIP"
            return _json_error_response(403, "Failed to establish IP address for the caller. Access denied.")
        matched = self._matches(ip)
        if action == "allow" and not matched:
            req.variables["_policy_error_reason"] = "CallerIpNotAllowed"
            req.variables["_policy_error_detail"] = "Caller IP address is not allowed. Access denied."
            return _json_error_response(403, _IP_FILTER_REFUSAL)
        if action == "forbid" and matched:
            req.variables["_policy_error_reason"] = "CallerIpBlocked"
            req.variables["_policy_error_detail"] = "Caller IP address is blocked. Access denied."
            return _json_error_response(403, _IP_FILTER_REFUSAL)
        return None


# What the caller is told; the reason stays in LastError. Observed on a live
# gateway for a forbidden address and for an allow-list miss, 2026-12-04.
_IP_FILTER_REFUSAL = "Forbidden"


_CORS_DEFAULT_PORTS = {"http": 80, "https": 443}


def _cors_origin_key(value: str) -> str:
    """Comparable form of an origin: lower case, default port made explicit.

    The docs say an omitted port means 80 for HTTP and 443 for HTTPS, and their
    own example lists origins with a trailing slash, while browsers send none.
    """
    text = value.strip().rstrip("/").lower()
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        return text
    if not parts.scheme or not parts.hostname:
        return text
    return f"{parts.scheme}://{parts.hostname}:{port or _CORS_DEFAULT_PORTS.get(parts.scheme, 0)}"


def _requested_headers(req: PolicyRequest) -> list[str]:
    asked = _header_ci(req.headers, "access-control-request-headers") or ""
    return [name.strip() for name in asked.split(",") if name.strip()]


@dataclass(frozen=True)
class Cors(PolicyNode):
    """The `cors` policy.

    https://learn.microsoft.com/en-us/azure/api-management/cors-policy

    The gateway answers a preflight through `apply_preflight` before the normal
    pipeline runs; `apply` handles the actual (simple or approved) request.

    Where the docs are silent or contradict themselves, this follows a live
    gateway (tests/test_live_apim_gateway.py, 2026-12-08):
    - `terminate-unmatched-request` defaults to `true`, and an unmatched request
      of any method gets an empty 200.
    - A preflight asking for a header or method the policy does not list is
      unmatched too. One nothing terminates goes on as an ordinary OPTIONS.
    - `allow-credentials` is sent on actual responses as well as preflights.
    - `Vary` is never sent, and `Access-Control-Max-Age` only when authored.
    - `*` origins with `allow-credentials="true"` are refused when saved. A
      configuration loaded from a file can still hold the pair, and the origin
      is then echoed, since a browser rejects a literal `*` with credentials.
    """

    origins: tuple[str, ...] = ()
    methods: tuple[str, ...] = ("GET", "POST")
    headers: tuple[str, ...] = ()
    expose_headers: tuple[str, ...] = ()
    allow_credentials: str | None = None
    terminate_unmatched_request: str | None = None
    preflight_max_age: str | None = None

    def _origin_matches(self, origin: str) -> bool:
        key = _cors_origin_key(origin)
        return any(item.strip() == "*" or _cors_origin_key(item) == key for item in self.origins)

    def _terminates_unmatched(self, req: PolicyRequest, runtime: PolicyRuntime | None) -> bool:
        return _policy_bool(self.terminate_unmatched_request, req, runtime, default=True)

    def _allow_origin_value(self, origin: str, credentials: bool) -> str:
        wildcard = any(item.strip() == "*" for item in self.origins)
        return "*" if wildcard and not credentials else origin

    def _common_headers(self, origin: str, req: PolicyRequest, runtime: PolicyRuntime | None) -> dict[str, str]:
        credentials = _policy_bool(self.allow_credentials, req, runtime)
        out = {"access-control-allow-origin": self._allow_origin_value(origin, credentials)}
        if credentials:
            out["access-control-allow-credentials"] = "true"
        return out

    def matches_preflight(self, origin: str, req: PolicyRequest, runtime: PolicyRuntime | None) -> bool:
        if not self._origin_matches(origin):
            return False
        method = (_header_ci(req.headers, "access-control-request-method") or "").upper()
        methods = {str(render_policy_value(item, req, runtime)).upper() for item in self.methods}
        if not methods & {"*", method}:
            return False
        allowed = {item.lower() for item in self.headers}
        return "*" in allowed or all(name.lower() in allowed for name in _requested_headers(req))

    def preflight_headers(self, origin: str, req: PolicyRequest, runtime: PolicyRuntime | None) -> dict[str, str]:
        """The answer to a preflight that matched: what it asked for, allowed."""
        out = self._common_headers(origin, req, runtime)
        out["access-control-allow-methods"] = _header_ci(req.headers, "access-control-request-method") or ""
        requested = _requested_headers(req)
        if requested:
            out["access-control-allow-headers"] = ", ".join(requested)
        if self.preflight_max_age is not None:
            out["access-control-max-age"] = str(_policy_int(self.preflight_max_age, req, runtime, default=0))
        return out

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        origin = _header_ci(req.headers, "origin")
        if origin is None:
            return None
        if self._origin_matches(origin):
            for name, value in self._common_headers(origin, req, runtime).items():
                _queue_response_header(req, name, value)
            if self.expose_headers:
                _queue_response_header(req, "access-control-expose-headers", ", ".join(self.expose_headers))
            _record_step(runtime, "cors", {"origin": origin, "matched": True})
            return None
        _record_step(runtime, "cors", {"origin": origin, "matched": False})
        if self._terminates_unmatched(req, runtime):
            return ResponseSpec(status_code=200, headers={})
        return None


def _parse_check_header(el: Element) -> CheckHeader:
    _reject_unknown_attributes(
        el, {"id", "name", "failed-check-httpcode", "failed-check-error-message", "ignore-case"}, "check-header"
    )
    name = _required_attr(el, "name", "check-header").strip()
    status_code = _required_attr(el, "failed-check-httpcode", "check-header").strip()
    ignore_case = _required_attr(el, "ignore-case", "check-header").strip()
    if not is_apim_expression(status_code) and not status_code.isdigit():
        raise HTTPException(status_code=500, detail="check-header failed-check-httpcode must be an integer")
    if not is_apim_expression(ignore_case) and ignore_case.lower() not in {"true", "false"}:
        raise HTTPException(status_code=500, detail="check-header ignore-case must be true or false")
    message = el.attrib.get("failed-check-error-message")
    if message is None:
        raise HTTPException(status_code=500, detail="check-header requires failed-check-error-message")
    values = tuple(_text_or_empty(item) for item in el.findall("value"))
    return CheckHeader(name=name, status_code=status_code, message=message, ignore_case=ignore_case, values=values)


def _parse_ip_range(el: Element) -> tuple[IpAddress, IpAddress]:
    try:
        low = ipaddress.ip_address((el.attrib.get("from") or "").strip())
        high = ipaddress.ip_address((el.attrib.get("to") or "").strip())
    except ValueError as exc:
        raise HTTPException(status_code=500, detail="ip-filter address-range needs valid from and to") from exc
    if low.version != high.version or low > high:
        raise HTTPException(status_code=500, detail="ip-filter address-range from must not exceed to")
    return low, high


def _parse_ip_address(el: Element) -> tuple[IpAddress, IpAddress]:
    try:
        ip = ipaddress.ip_address(_text_or_empty(el))
    except ValueError as exc:
        raise HTTPException(status_code=500, detail="ip-filter address must be a single IP address") from exc
    return ip, ip


def _cors_values(el: Element, section: str, child: str) -> tuple[str, ...]:
    parent = el.find(section)
    if parent is None:
        return ()
    return tuple(value for item in parent.findall(child) if (value := _text_or_empty(item)))


def _parse_cors(el: Element) -> Cors:
    methods_el = el.find("allowed-methods")
    methods = _cors_values(el, "allowed-methods", "method") or ("GET", "POST")
    return Cors(
        origins=_cors_values(el, "allowed-origins", "origin"),
        methods=methods,
        headers=_cors_values(el, "allowed-headers", "header"),
        expose_headers=_cors_values(el, "expose-headers", "header"),
        allow_credentials=el.attrib.get("allow-credentials"),
        terminate_unmatched_request=el.attrib.get("terminate-unmatched-request"),
        preflight_max_age=methods_el.attrib.get("preflight-result-max-age") if methods_el is not None else None,
    )


def _parse_ip_filter(el: Element) -> IpFilter:
    _reject_unknown_attributes(el, {"id", "action"}, "ip-filter")
    action = _required_attr(el, "action", "ip-filter").strip()
    if not is_apim_expression(action) and action.lower() not in {"allow", "forbid"}:
        raise HTTPException(status_code=500, detail="ip-filter action must be allow or forbid")
    unsupported = [child.tag for child in el if child.tag not in {"address", "address-range"}]
    if unsupported:
        raise HTTPException(status_code=500, detail=f"ip-filter unsupported element: {unsupported[0]}")
    ranges = tuple(_parse_ip_address(child) for child in el.findall("address")) + tuple(
        _parse_ip_range(child) for child in el.findall("address-range")
    )
    if not ranges:
        raise HTTPException(status_code=500, detail="ip-filter requires an address or address-range")
    return IpFilter(action=action, ranges=ranges)
