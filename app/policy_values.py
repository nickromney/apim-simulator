"""Helpers the policy elements share.

Rendering attribute values and expressions, reading them as booleans and
numbers, recording trace entries, queueing response headers, and reading
element text and attributes while parsing.
"""

from __future__ import annotations

import time
from collections.abc import Container, Mapping, MutableMapping
from typing import Any
from xml.etree.ElementTree import Element

from fastapi import HTTPException

from app import trace_entries
from app.apim_expr import (
    CalloutResponse,
    JwtValue,
    build_expression_context,
    evaluate_apim_expression,
    is_apim_expression,
)
from app.gateway_errors import gateway_error_body
from app.named_values import mask_secret_data, resolve_named_values_in_text
from app.policy_model import MultiValueMap, PolicyRequest, PolicyRuntime, ResponseSpec, abandoned_by_wait


def _json_error_response(status_code: int, message: str) -> ResponseSpec:
    """APIM's JSON error envelope, as the other policies in this module return."""
    return ResponseSpec(
        status_code=status_code,
        headers={"content-type": "application/json"},
        body=_json_throttle_body(status_code, message),
    )


def _header_ci(headers: Mapping[str, str], name: str) -> str | None:
    for key, value in headers.items():
        if key.lower() == name:
            return value
    return None


def _request_headers(req: PolicyRequest) -> MultiValueMap:
    return req.headers


def _request_query(req: PolicyRequest) -> MultiValueMap:
    return req.query


def _response_header_target(req: PolicyRequest) -> MutableMapping[str, str]:
    if req.response_headers is not None:
        return req.response_headers
    return req.headers


def _pending_response_headers(req: PolicyRequest) -> dict[str, str]:
    pending = req.variables.get("_pending_response_headers")
    if isinstance(pending, dict):
        return pending
    pending = {}
    req.variables["_pending_response_headers"] = pending
    return pending


def _queue_response_header(req: PolicyRequest, name: str, value: Any) -> None:
    _pending_response_headers(req)[name.lower()] = _stringify_policy_value(value)


def apply_pending_response_headers(req: PolicyRequest, headers: MutableMapping[str, str]) -> None:
    pending = req.variables.get("_pending_response_headers")
    if not isinstance(pending, dict):
        return
    for name, value in pending.items():
        headers[name.lower()] = str(value)


def _policy_bool(
    value: Any,
    req: PolicyRequest,
    runtime: PolicyRuntime | None = None,
    *,
    default: bool = False,
) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    resolved = evaluate_policy_value(value, req, runtime)
    if isinstance(resolved, bool):
        return resolved
    text = _stringify_policy_value(resolved).strip().lower()
    if text in {"true", "1", "yes"}:
        return True
    if text in {"false", "0", "no", ""}:
        return False
    return default


def _policy_int(
    value: Any,
    req: PolicyRequest,
    runtime: PolicyRuntime | None = None,
    *,
    default: int = 0,
) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return int(value)
    return _resolved_int(evaluate_policy_value(value, req, runtime), default)


def _resolved_int(resolved: Any, default: int) -> int:
    """An evaluated policy value as an int; text that is not a number raises ValueError."""
    if isinstance(resolved, bool):
        return int(resolved)
    if isinstance(resolved, (int, float)):
        return int(resolved)
    text = _stringify_policy_value(resolved).strip()
    if not text:
        return default
    return int(float(text))


def _validated_policy_int(
    value: str | None,
    req: PolicyRequest,
    runtime: PolicyRuntime | None,
    *,
    name: str,
    minimum: int,
) -> int:
    # The expression's own failure is the policy's; only the conversion is refused here.
    resolved = evaluate_policy_value(value, req, runtime) if isinstance(value, str) else value
    try:
        number = 0 if value is None else _resolved_int(resolved, 0)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=500, detail=f"{name} must be an integer") from exc
    if number < minimum:
        raise HTTPException(status_code=500, detail=f"{name} must be >= {minimum}")
    return number


def _positive_policy_int(value: str | None, req: PolicyRequest, runtime: PolicyRuntime | None, *, name: str) -> int:
    return _validated_policy_int(value, req, runtime, name=name, minimum=1)


def _nonnegative_policy_int(
    value: str | None,
    req: PolicyRequest,
    runtime: PolicyRuntime | None,
    *,
    name: str,
    default: int = 1,
) -> int:
    return _validated_policy_int(value or str(default), req, runtime, name=name, minimum=0)


def _policy_float(
    value: str | None,
    req: PolicyRequest,
    runtime: PolicyRuntime | None = None,
    *,
    default: float = 0.0,
) -> float:
    if value is None:
        return default
    resolved = evaluate_policy_value(value, req, runtime)
    if isinstance(resolved, bool):
        return float(resolved)
    if isinstance(resolved, (int, float)):
        return float(resolved)
    text = _stringify_policy_value(resolved).strip()
    if not text:
        return default
    try:
        return float(text)
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=f"Invalid numeric policy value: {text}") from exc


def _is_deferred_expression(value: str | None) -> bool:
    return value is not None and is_apim_expression(value)


def _policy_now(runtime: PolicyRuntime | None) -> float:
    """Read the runtime clock, falling back to wall time for normal requests."""
    return runtime.clock() if runtime is not None and runtime.clock is not None else time.time()


def _json_throttle_body(status_code: int, message: str) -> bytes:
    return gateway_error_body(status_code, message)


def _stringify_policy_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, float) and value.is_integer() and abs(value) < 1e15:
        # C# prints a whole double without a fraction: 1.0 is "1".
        return str(int(value))
    return str(value)


def _trace_safe_value(runtime: PolicyRuntime | None, value: Any) -> Any:
    if isinstance(value, JwtValue):
        value = {
            "type": "jwt",
            "subject": value.Subject,
            "issuer": value.Issuer,
            "audiences": value.Audiences,
            "claims": sorted(value.Claims.keys()),
        }
    elif isinstance(value, CalloutResponse):
        value = {
            "type": "response",
            "status_code": value.StatusCode,
            "reason": value.ReasonPhrase,
            "headers": dict(value.Headers),
            "body_text": value.Body.AsString(preserve_content=True)[:512],
        }
    if runtime and runtime.gateway_config:
        return mask_secret_data(value, runtime.gateway_config)
    return value


def _record_step(runtime: PolicyRuntime | None, step: str, detail: dict[str, Any]) -> None:
    if runtime is None or runtime.trace is None:
        return
    runtime.trace.steps.append({"step": step, **_trace_safe_value(runtime, detail)})


def _record_variable_write(runtime: PolicyRuntime | None, name: str, value: Any, source: str) -> None:
    if runtime is None or runtime.trace is None:
        return
    if abandoned_by_wait():  # the write was dropped; see WaitVariables
        return
    runtime.trace.variable_writes.append({"name": name, "source": source, "value": _trace_safe_value(runtime, value)})


def _record_entry(runtime: PolicyRuntime | None, req: PolicyRequest, source: str, data: Any) -> None:
    """Add an entry in Azure's listTrace shape; `data` comes from a builder in app.trace_entries."""
    if runtime is None or runtime.trace is None:
        return
    safe = _trace_safe_value(runtime, data)
    runtime.trace.entries.append(trace_entries.entry(runtime.trace.started, req.section, source, safe))


def _record_expression(
    runtime: PolicyRuntime | None, req: PolicyRequest, source: str, template: str, value: Any
) -> None:
    """Record that an `@(...)` expression gave a string, as Azure does before the policy's own entry."""
    text = (template or "").strip()
    if isinstance(value, str) and text.startswith("@(") and text.endswith(")"):
        _record_entry(runtime, req, source, trace_entries.expression_evaluated(text[2:-1], value))


def _record_send_request(runtime: PolicyRuntime | None, payload: dict[str, Any]) -> None:
    if runtime is None or runtime.trace is None:
        return
    runtime.trace.send_requests.append(_trace_safe_value(runtime, payload))


def _record_jwt_validation(runtime: PolicyRuntime | None, payload: dict[str, Any]) -> None:
    if runtime is None or runtime.trace is None:
        return
    runtime.trace.jwt_validations.append(_trace_safe_value(runtime, payload))


def evaluate_policy_value(template: str, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> Any:
    source = template or ""
    if runtime and runtime.gateway_config and not runtime.policy_named_values_resolved:
        source = resolve_named_values_in_text(source, runtime.gateway_config)
    return evaluate_apim_expression(source, build_expression_context(req)) if is_apim_expression(source) else source


def render_policy_value(template: str, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> str:
    return _stringify_policy_value(evaluate_policy_value(template, req, runtime))


def _text_or_empty(el: Element | None) -> str:
    if el is None or el.text is None:
        return ""
    return el.text.strip()


def _policy_value_or_empty(el: Element) -> str:
    attr_value = el.attrib.get("value")
    if attr_value is not None:
        return attr_value.strip()
    value_el = el.find("value")
    if value_el is not None:
        return _text_or_empty(value_el)
    return _text_or_empty(el)


def _policy_values(el: Element) -> tuple[str, ...]:
    values = tuple(_text_or_empty(item) for item in el.findall("value"))
    return values or (_policy_value_or_empty(el),)


def _required_attr(el: Element, name: str, policy_name: str) -> str:
    value = el.attrib.get(name)
    if value is None or not value.strip():
        raise HTTPException(status_code=500, detail=f"{policy_name} requires {name}")
    return value


def undeclared_attribute(el: Element, allowed: Container[str], policy: str) -> str | None:
    """Azure's refusal of the first attribute a policy does not declare, or None.

    It names the policy even when the attribute is on a child element. Azure adds
    a line and column, which the parser cannot know.
    """
    unknown = next((name for name in el.attrib if name not in allowed), None)
    return None if unknown is None else f"Error in element '{policy}': The '{unknown}' attribute is not declared."


def _reject_unknown_attributes(el: Element, allowed: Container[str], policy_name: str) -> None:
    """`policy_name` may go on to name the child element, as in 'validate-headers header'."""
    refusal = undeclared_attribute(el, allowed, policy_name.split()[0])
    if refusal is not None:
        raise HTTPException(status_code=500, detail=refusal)


def _static_policy_name(el: Element, name: str, policy_name: str) -> str | None:
    value = el.attrib.get(name)
    if value is not None and is_apim_expression(value):
        raise HTTPException(status_code=500, detail=f"{policy_name} {name} does not allow policy expressions")
    return value.strip() if value is not None else None
